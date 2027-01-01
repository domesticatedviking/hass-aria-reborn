"""Aria Reborn Wi-Fi Bridge: a private Wi-Fi network for a Fitbit Aria scale.

Runs on Home Assistant OS as an add-on with host networking. It:

* runs an access point (hostapd) that only the scale joins,
* answers DHCP and DNS on it (dnsmasq), sending every name, including
  www.fitbit.com, to the bridge itself,
* relays the scale's ``/scale/*`` requests to Home Assistant, on a secret path
  the integration gives it, and only for the scale's own MAC address,
* firewalls that network: its devices get DHCP, DNS and the relay, nothing
  else, and nothing is routed from it,
* pairs scales: it joins a scale's setup network ("Aria XXXXXX") and sends it
  Wi-Fi settings, then goes back to running the access point,
* offers a small JSON API on 127.0.0.1 so the Aria Reborn integration can
  start pairing and show progress.

Only the Python standard library is used.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import ipaddress
import json
import logging
from pathlib import Path
import re
import secrets
import signal
import socket
import ssl
import string
import subprocess
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

_LOGGER = logging.getLogger("aria_bridge")

AP_ADDRESS = "10.240.0.1"
AP_NETWORK = ipaddress.ip_network("10.240.0.0/24")
DHCP_RANGE = ("10.240.0.10", "10.240.0.60")

# The scale's own setup network.
SCALE_SETUP_HOST = "192.168.240.1"
SCALE_SETUP_CLIENT = "192.168.240.177/24"
SCALE_SSID_RE = re.compile(r"^Aria [0-9A-Fa-f]{6}$")

# A second, virtual interface on the same chip joins the scale's setup network
# while the access point stays up (needs both on the same channel).
STATION_INTERFACE = "ariasta0"

# The scale's reply when it can't see the network it was given.
SCALE_ERROR_NETWORK_NOT_FOUND = 2

SYS_NET = Path("/sys/class/net")

# Friendly names for built-in Wi-Fi chips, by kernel driver.
BUILTIN_CHIPS = {
    "brcmfmac": "Broadcom",
    "iwlwifi": "Intel",
    "ath9k": "Qualcomm Atheros",
    "ath10k_pci": "Qualcomm Atheros",
    "rtw88_8822ce": "Realtek",
}

API_HOST = "127.0.0.1"
API_PORT = 8732

IP_FREEBIND = 15  # Linux: bind to an address the interface doesn't have yet.


class BridgeError(Exception):
    """A problem worth showing to the user."""


class FirewallError(BridgeError):
    """The firewall couldn't be set up, so the scale's network stays off."""


# --------------------------------------------------------------------------
# Options


@dataclass
class Options:
    """Add-on options, from /data/options.json."""

    ssid: str = "AriaBridge"
    password: str = ""
    country: str = "US"
    channel: int = 6
    interface: str = "auto"
    pairing_interface: str = ""
    wpa_compatibility: bool = False
    home_assistant_url: str = "http://127.0.0.1:8123"

    @classmethod
    def load(cls, path: Path) -> Options:
        """Read options, ignoring unknown keys."""
        data = json.loads(path.read_text()) if path.exists() else {}
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)

    def validate(self) -> None:
        """Raise BridgeError for settings hostapd would reject."""
        if not 1 <= len(self.ssid.encode()) <= 32:
            raise BridgeError("ssid must be 1-32 bytes long")
        if self.password and not 8 <= len(self.password) <= 63:
            raise BridgeError("password must be 8-63 characters")
        if not re.fullmatch(r"[A-Z]{2}", self.country):
            raise BridgeError("country must be a two-letter code such as US or GB")
        if not 1 <= self.channel <= 13:
            raise BridgeError("channel must be between 1 and 13 (2.4 GHz)")
        self.interface = self.interface.strip() or "auto"
        self.pairing_interface = self.pairing_interface.strip()


def load_or_create_password(options: Options, data_dir: Path) -> str:
    """Use the configured password, or a generated one kept in /data."""
    if options.password:
        return options.password
    stored = data_dir / "wifi_password"
    if stored.exists() and 8 <= len(stored.read_text().strip()) <= 63:
        return stored.read_text().strip()
    alphabet = string.ascii_letters + string.digits
    password = "".join(secrets.choice(alphabet) for _ in range(20))
    stored.write_text(password)
    return password


# --------------------------------------------------------------------------
# Talking to the system


class Runner:
    """Runs system commands. Replaced by a fake in tests."""

    def run(self, *cmd: str, check: bool = True, timeout: float = 30) -> str:
        _LOGGER.debug("$ %s", " ".join(cmd))
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout, check=False
            )
        except FileNotFoundError as err:
            if check:
                raise BridgeError(f"{cmd[0]} is not installed") from err
            _LOGGER.warning("%s is not installed; skipping", cmd[0])
            return ""
        except subprocess.TimeoutExpired as err:
            if check:
                raise BridgeError(f"{' '.join(cmd)} timed out") from err
            return ""
        if check and result.returncode != 0:
            raise BridgeError(f"{' '.join(cmd)} failed: {(result.stderr or result.stdout).strip()}")
        return result.stdout

    def start(self, *cmd: str) -> subprocess.Popen:
        _LOGGER.debug("$ %s &", " ".join(cmd))
        return subprocess.Popen(cmd)


class Radio:
    """One Wi-Fi interface."""

    def __init__(self, runner: Runner, interface: str) -> None:
        self.runner = runner
        self.interface = interface

    def exists(self) -> bool:
        return Path(f"/sys/class/net/{self.interface}").exists()

    def ipv4_addresses(self) -> list[str]:
        out = self.runner.run("ip", "-4", "-o", "addr", "show", "dev", self.interface)
        return re.findall(r"inet (\S+)", out)

    def take_from_networkmanager(self) -> None:
        """Stop NetworkManager from managing the interface while we use it."""
        self.runner.run("nmcli", "device", "set", self.interface, "managed", "no", check=False)

    def give_back_to_networkmanager(self) -> None:
        self.runner.run("nmcli", "device", "set", self.interface, "managed", "yes", check=False)

    def prepare(self) -> None:
        self.runner.run("rfkill", "unblock", "wifi", check=False)
        self.flush()
        self.runner.run("iw", "dev", self.interface, "set", "type", "managed", check=False)
        self.runner.run("ip", "link", "set", self.interface, "up")

    def flush(self) -> None:
        self.runner.run("ip", "addr", "flush", "dev", self.interface, check=False)

    def add_address(self, cidr: str) -> None:
        self.runner.run("ip", "addr", "add", cidr, "dev", self.interface)

    def scan(self) -> list[tuple[str, int | None]]:
        """Return (SSID, channel) for each network in range."""
        out = self.runner.run("iw", "dev", self.interface, "scan", check=False, timeout=20)
        return parse_scan(out)

    def mac_address(self) -> str | None:
        try:
            return Path(f"/sys/class/net/{self.interface}/address").read_text().strip()
        except OSError:
            return None

    def add_station(self, name: str) -> Radio:
        """Create a virtual client interface on the same chip."""
        cmd = ["iw", "dev", self.interface, "interface", "add", name, "type", "managed"]
        if mac := self.mac_address():
            # A distinct, locally administered address for the second interface.
            first = (int(mac[:2], 16) | 0x02) ^ 0x04
            cmd += ["addr", f"{first:02x}{mac[2:]}"]
        self.runner.run(*cmd)
        station = Radio(self.runner, name)
        station.take_from_networkmanager()
        return station

    def delete(self) -> None:
        self.runner.run("iw", "dev", self.interface, "del", check=False)

    def connect_open(self, ssid: str) -> None:
        self.runner.run("iw", "dev", self.interface, "connect", ssid)

    def connected_ssid(self) -> str | None:
        out = self.runner.run("iw", "dev", self.interface, "link", check=False)
        if "Connected to" not in out:
            return None
        match = re.search(r"^\s*SSID: (.*)$", out, re.MULTILINE)
        return match.group(1).strip() if match else None

    def disconnect(self) -> None:
        self.runner.run("iw", "dev", self.interface, "disconnect", check=False)


def parse_scan(output: str) -> list[tuple[str, int | None]]:
    """Parse ``iw dev X scan`` output into (SSID, channel) pairs."""
    networks = []
    for block in re.split(r"^BSS ", output, flags=re.MULTILINE)[1:]:
        ssid = re.search(r"^\s*SSID: (.*)$", block, re.MULTILINE)
        if not ssid:
            continue
        channel: int | None = None
        if ds := re.search(r"DS Parameter set: channel (\d+)", block):
            channel = int(ds.group(1))
        elif freq := re.search(r"^\s*freq: (\d+)", block, re.MULTILINE):
            mhz = int(freq.group(1))
            if 2412 <= mhz <= 2472:
                channel = (mhz - 2407) // 5
        networks.append((ssid.group(1).strip(), channel))
    return networks


# --------------------------------------------------------------------------
# Choosing Wi-Fi adapters


@dataclass
class Adapter:
    """A Wi-Fi adapter, as found on the system."""

    name: str
    mac: str
    usb: bool
    description: str
    ap_capable: bool
    # Why Home Assistant needs this adapter for itself, if it does.
    in_use: str | None = None
    # Wi-Fi is set up on it in Home Assistant, but not connected: automatic
    # selection leaves it alone; choosing it explicitly is allowed.
    reserved: str | None = None

    @property
    def usable(self) -> bool:
        return self.ap_capable and self.in_use is None

    @property
    def free(self) -> bool:
        """Usable, and fine to pick automatically."""
        return self.usable and self.reserved is None

    @property
    def label(self) -> str:
        return f"{self.name}: {'USB' if self.usb else 'built-in'}, {self.description}"

    @property
    def problem(self) -> str | None:
        """Why the bridge can't use this adapter, or None."""
        if self.in_use:
            return self.in_use
        if not self.ap_capable:
            return "can't run a Wi-Fi network (no access-point mode on 2.4 GHz)"
        return None

    def as_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "label": self.label,
            "usable": self.usable,
            "free": self.free,
            "problem": self.problem,
        }


def _read(path: Path) -> str:
    try:
        return path.read_text().strip()
    except OSError:
        return ""


def _usb_device_dir(device: Path) -> Path | None:
    """The USB device directory above a network device in sysfs, if any."""
    for directory in (device, *device.parents):
        if (directory / "idVendor").exists():
            return directory
        if directory.name in ("devices", "sys", ""):
            break
    return None


def supports_access_point(phy_info: str) -> bool:
    """Whether ``iw phy X info`` lists AP mode and a 2.4 GHz channel."""
    modes = re.search(r"Supported interface modes:\n((?:\s+\* .*\n?)+)", phy_info)
    has_ap = bool(modes) and re.search(r"^\s+\* AP$", modes.group(1), re.MULTILINE) is not None
    channels = re.findall(r"^\s*\* 24\d\d(?:\.\d+)? MHz.*$", phy_info, re.MULTILINE)
    has_24ghz = any("disabled" not in line for line in channels)
    return has_ap and has_24ghz


def _networkmanager_states(runner: Runner) -> dict[str, str]:
    out = runner.run("nmcli", "-t", "-f", "DEVICE,STATE", "device", check=False)
    states = {}
    for line in out.splitlines():
        device, _, state = line.partition(":")
        states[device] = state
    return states


def _networkmanager_wifi_profiles(runner: Runner) -> set[str]:
    """Interfaces that have a Wi-Fi connection set to connect automatically."""
    out = runner.run("nmcli", "-t", "-f", "UUID,TYPE", "connection", "show", check=False)
    interfaces = set()
    for line in out.splitlines():
        uuid, _, kind = line.partition(":")
        if kind != "802-11-wireless":
            continue
        details = runner.run(
            "nmcli",
            "-g",
            "connection.interface-name,connection.autoconnect",
            "connection",
            "show",
            uuid,
            check=False,
        ).splitlines()
        if len(details) >= 2 and details[0] and details[1] == "yes":
            interfaces.add(details[0])
    return interfaces


def discover_adapters(
    runner: Runner, sys_net: Path = SYS_NET, ours: frozenset[str] = frozenset()
) -> list[Adapter]:
    """Find the Wi-Fi adapters, and which ones Home Assistant needs.

    ``ours`` are the interfaces the bridge is running; they aren't checked for
    use by Home Assistant (they have the bridge's address and are unmanaged).
    """
    try:
        names = sorted(p.name for p in sys_net.iterdir())
    except OSError:
        return []
    wireless = [
        n
        for n in names
        if n != STATION_INTERFACE
        and ((sys_net / n / "wireless").exists() or (sys_net / n / "phy80211").exists())
    ]
    if not wireless:
        return []
    states = _networkmanager_states(runner)
    profiles = _networkmanager_wifi_profiles(runner)

    adapters = []
    for name in wireless:
        path = sys_net / name
        device = (path / "device").resolve()
        driver = (path / "device" / "driver").resolve().name if (path / "device").exists() else ""
        usb_dir = _usb_device_dir(device) if (path / "device").exists() else None
        if usb_dir is not None:
            names = (_read(usb_dir / "manufacturer"), _read(usb_dir / "product"))
            description = " ".join(n for n in names if n) or (
                f"USB ID {_read(usb_dir / 'idVendor')}:{_read(usb_dir / 'idProduct')}"
            )
        else:
            description = BUILTIN_CHIPS.get(driver) or (f"driver {driver}" if driver else "unknown")
        phy = _read(path / "phy80211" / "name")
        info = runner.run("iw", "phy", phy, "info", check=False) if phy else ""

        in_use = reserved = None
        if name not in ours:
            out = runner.run("ip", "-4", "-o", "addr", "show", "dev", name, check=False)
            addresses = re.findall(r"inet (\S+)", out)
            foreign = [a for a in addresses if ipaddress.ip_interface(a).ip not in AP_NETWORK]
            state = states.get(name, "")
            if foreign:
                in_use = f"is in use by Home Assistant (address {', '.join(foreign)})"
            elif state.startswith("connect"):
                in_use = "is in use by Home Assistant's network connection"
            elif name in profiles:
                reserved = "is set up for Home Assistant's own Wi-Fi (Settings > System > Network)"

        adapters.append(
            Adapter(
                name=name,
                mac=_read(path / "address").lower(),
                usb=usb_dir is not None,
                description=description,
                ap_capable=supports_access_point(info),
                in_use=in_use,
                reserved=reserved,
            )
        )
    return adapters


@dataclass
class AdapterChoice:
    """Adapters chosen in Home Assistant, and the last automatic picks.

    ``interface`` is "app" (follow the app's option) or a MAC address;
    ``pairing_interface`` is "app", "same" or a MAC address. Automatic picks
    are remembered by MAC address, because USB adapters' names (wlan1,
    wlan2) can swap between restarts.
    """

    interface: str = "app"
    pairing_interface: str = "app"
    remembered: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> AdapterChoice:
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return cls()
        return cls(
            interface=str(data.get("interface") or "app"),
            pairing_interface=str(data.get("pairing_interface") or "app"),
            remembered={k: str(v) for k, v in (data.get("remembered") or {}).items()},
        )

    def save(self, path: Path) -> None:
        path.write_text(json.dumps(asdict(self)))


@dataclass
class Selection:
    """The adapters to use, and anything worth telling the user."""

    ap: Adapter | None
    pair: Adapter | None  # None: pair with the network's own adapter
    error: str | None = None
    notes: list[str] = field(default_factory=list)
    ap_automatic: bool = False
    pair_automatic: bool = False


def _find(adapters: list[Adapter], key: str | None) -> Adapter | None:
    if not key:
        return None
    key = key.lower()
    return next((a for a in adapters if key in (a.name.lower(), a.mac)), None)


def _rank(adapter: Adapter) -> tuple[bool, str]:
    # USB adapters first: someone plugged them in for this, and they usually
    # have the better antenna. Then by name, for a stable order.
    return (not adapter.usb, adapter.name)


def no_adapter_message(adapters: list[Adapter]) -> str:
    if not adapters:
        return (
            "No Wi-Fi adapter was found. Plug in a USB Wi-Fi adapter that supports "
            "access-point mode."
        )
    reasons = "; ".join(f"{a.name} {a.problem or a.reserved}" for a in adapters)
    return (
        f"No Wi-Fi adapter is free to run the scale's network ({reasons}). Plug in a USB "
        "Wi-Fi adapter, or connect Home Assistant by Ethernet and turn off its Wi-Fi "
        "under Settings > System > Network."
    )


def select_adapters(adapters: list[Adapter], options: Options, choice: AdapterChoice) -> Selection:
    """Decide which adapters run the network and pair scales.

    The choice made in Home Assistant wins, then the app's options, then an
    automatic pick that prefers a free USB adapter and sticks to the adapter
    picked last time.
    """
    notes: list[str] = []
    ap: Adapter | None = None
    ap_automatic = False

    if choice.interface != "app":
        chosen = _find(adapters, choice.interface)
        if chosen is not None and chosen.usable:
            ap = chosen
        else:
            why = chosen.problem if chosen else "is not connected"
            name = chosen.name if chosen else choice.interface
            notes.append(
                f"The adapter chosen in Home Assistant ({name}) {why}; "
                "using the app's setting instead."
            )
    if ap is None and options.interface != "auto":
        named = _find(adapters, options.interface)
        if named is None:
            return Selection(
                None,
                None,
                f"Wi-Fi adapter {options.interface} was not found. Set the app's Wi-Fi "
                "adapter option to auto, or choose an adapter in Home Assistant.",
                notes,
            )
        if named.in_use or not named.ap_capable:
            return Selection(
                None,
                None,
                f"{named.name} {named.problem}. Choose another adapter, or set the app's "
                "Wi-Fi adapter option to auto.",
                notes,
            )
        ap = named
    if ap is None:
        remembered = _find(adapters, choice.remembered.get("interface"))
        free = sorted((a for a in adapters if a.free), key=_rank)
        if remembered is not None and remembered.free:
            ap = remembered
        elif free:
            ap = free[0]
        else:
            return Selection(None, None, no_adapter_message(adapters), notes)
        ap_automatic = True

    others = sorted((a for a in adapters if a.free and a.mac != ap.mac), key=_rank)
    pair: Adapter | None = None
    pair_automatic = False
    decided = False
    if choice.pairing_interface == "same":
        decided = True
    elif choice.pairing_interface != "app":
        chosen = _find(adapters, choice.pairing_interface)
        if chosen is not None and chosen.mac == ap.mac:
            decided = True
        elif chosen is not None and chosen.usable:
            pair, decided = chosen, True
        else:
            why = chosen.problem if chosen else "is not connected"
            notes.append(
                f"The pairing adapter chosen in Home Assistant "
                f"({chosen.name if chosen else choice.pairing_interface}) {why}; using the "
                "app's setting instead."
            )
    if not decided:
        setting = options.pairing_interface
        if setting.lower() == "none":
            pass
        elif setting and setting.lower() != "auto":
            named = _find(adapters, setting)
            if named is not None and named.mac == ap.mac:
                pass
            elif named is not None and named.usable:
                pair = named
            else:
                why = named.problem if named else "was not found"
                notes.append(f"Pairing adapter {setting} {why}; pairing uses {ap.name} instead.")
        else:
            remembered = _find(adapters, choice.remembered.get("pairing_interface"))
            if remembered is not None and remembered in others:
                pair = remembered
            elif others:
                pair = others[0]
            pair_automatic = pair is not None

    return Selection(ap, pair, None, notes, ap_automatic, pair_automatic)


def hostapd_config(
    options: Options,
    password: str,
    interface: str,
    channel: int | None = None,
    accept_file: Path | None = None,
) -> str:
    """Configuration for the scale's access point.

    With ``accept_file``, only the MAC addresses listed in it may join.
    """
    lines = [
        f"interface={interface}",
        "driver=nl80211",
        f"ssid={options.ssid}",
        f"country_code={options.country}",
        "ieee80211d=1",
        "hw_mode=g",
        f"channel={channel or options.channel}",
        "auth_algs=1",
        "wmm_enabled=1",
        "ignore_broadcast_ssid=0",
        "wpa_key_mgmt=WPA-PSK",
        f"wpa_passphrase={password}",
    ]
    if options.wpa_compatibility:
        lines += ["wpa=3", "wpa_pairwise=TKIP CCMP", "rsn_pairwise=CCMP"]
    else:
        lines += ["wpa=2", "rsn_pairwise=CCMP"]
    if accept_file is not None:
        lines += ["macaddr_acl=1", f"accept_mac_file={accept_file}"]
    return "\n".join(lines) + "\n"


def dnsmasq_config(interface: str, lease_file: Path) -> str:
    """DHCP and DNS for the access point. Every name resolves to the bridge."""
    return (
        "\n".join(
            [
                f"interface={interface}",
                "bind-dynamic",
                "except-interface=lo",
                "no-resolv",
                "no-hosts",
                f"address=/#/{AP_ADDRESS}",
                f"dhcp-range={DHCP_RANGE[0]},{DHCP_RANGE[1]},255.255.255.0,12h",
                f"dhcp-option=option:router,{AP_ADDRESS}",
                f"dhcp-option=option:dns-server,{AP_ADDRESS}",
                f"dhcp-leasefile={lease_file}",
                "dhcp-authoritative",
            ]
        )
        + "\n"
    )


class AccessPoint:
    """hostapd and dnsmasq on one interface."""

    def __init__(
        self,
        runner: Runner,
        radio: Radio | None,
        options: Options,
        password: str,
        run_dir: Path,
        *,
        firewall: Firewall | None = None,
        acl=None,
    ) -> None:
        self.runner = runner
        self.radio = radio
        self.options = options
        self.password = password
        self.run_dir = run_dir
        self.firewall = firewall
        # Returns the MACs allowed to join, or None for any device.
        self._acl = acl or (lambda: None)
        self.applied_acl: list[str] | None = None
        self._procs: list[subprocess.Popen] = []
        self._lock = threading.RLock()
        self.error: str | None = None
        self.channel = options.channel

    @property
    def running(self) -> bool:
        return bool(self._procs) and all(p.poll() is None for p in self._procs)

    @property
    def lease_file(self) -> Path:
        return self.run_dir / "dnsmasq.leases"

    def start(self, channel: int | None = None) -> None:
        """Start (or restart) the network, optionally on another channel."""
        with self._lock:
            if channel:
                self.channel = channel
            self._start()

    def _start(self) -> None:
        self._stop()
        self.error = None
        if self.radio is None:
            self.error = "No Wi-Fi adapter is available for the scale's network"
            raise BridgeError(self.error)
        iface = self.radio.interface
        # The firewall goes up before any device can join. Without it the
        # network stays off: fail closed.
        if self.firewall is not None:
            self.firewall.apply(iface)
            if self.firewall.error:
                self.error = f"{self.firewall.error}. The scale's Wi-Fi network stays off"
                raise FirewallError(self.error)
        self.radio.prepare()
        self.radio.add_address(f"{AP_ADDRESS}/{AP_NETWORK.prefixlen}")
        acl = self._acl()
        accept_file = None
        if acl is not None:
            accept_file = self.run_dir / "hostapd.accept"
            accept_file.write_text("".join(f"{mac}\n" for mac in acl))
        self.applied_acl = acl
        hostapd_conf = self.run_dir / "hostapd.conf"
        hostapd_conf.write_text(
            hostapd_config(self.options, self.password, iface, self.channel, accept_file)
        )
        dnsmasq_conf = self.run_dir / "dnsmasq.conf"
        dnsmasq_conf.write_text(dnsmasq_config(iface, self.lease_file))
        self._procs.append(self.runner.start("hostapd", str(hostapd_conf)))
        time.sleep(2)
        self._procs.append(
            self.runner.start("dnsmasq", "--keep-in-foreground", f"--conf-file={dnsmasq_conf}")
        )
        time.sleep(1)
        if not self.running:
            self.error = "hostapd or dnsmasq exited; see the app log"
            raise BridgeError(self.error)
        _LOGGER.info(
            "Wi-Fi network %r is up on %s, channel %s; %s",
            self.options.ssid,
            iface,
            self.channel,
            "any device with the password may join (learning the scale)"
            if acl is None
            else f"only {', '.join(acl)} may join",
        )

    def stop(self) -> None:
        with self._lock:
            self._stop()

    def _stop(self) -> None:
        for proc in self._procs:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        self._procs.clear()
        if self.radio is not None:
            self.radio.flush()

    def clients(self) -> list[dict[str, str]]:
        """Devices with a DHCP lease on the bridge."""
        if not self.lease_file.exists():
            return []
        clients = []
        for line in self.lease_file.read_text().splitlines():
            parts = line.split()
            if len(parts) >= 4:
                clients.append({"mac": parts[1], "ip": parts[2], "name": parts[3]})
        return clients


# --------------------------------------------------------------------------
# Pairing


@dataclass
class PairingStatus:
    """What the pairing process is doing, as reported to the integration."""

    state: str = "idle"  # idle, searching, joining, sending, done, error, cancelled
    message: str = ""
    scale: str | None = None
    target_ssid: str | None = None
    started: float | None = None
    finished: float | None = None


def make_token() -> str:
    """A token in the format fitbit.com used; any value is accepted."""
    alphabet = string.ascii_uppercase + string.digits

    def pick(n: int) -> str:
        return "".join(secrets.choice(alphabet) for _ in range(n))

    return f"{pick(6)}-{pick(9)}"


def send_wifi_settings(ssid: str, password: str, host: str = SCALE_SETUP_HOST) -> str:
    """Send Wi-Fi settings to a scale in setup mode and return its reply."""
    query = urllib.parse.urlencode({"ssid": ssid, "custom_password": password})
    request = urllib.request.Request(
        f"http://{host}/scale/setup?{query}",
        headers={"Cookie": f"token={make_token()}"},
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        return response.read().decode(errors="replace").strip()


def fetch_setup_page(host: str = SCALE_SETUP_HOST) -> str:
    """Fetch the scale's own setup web page, for the log."""
    with urllib.request.urlopen(f"http://{host}/", timeout=10) as response:
        return response.read(50_000).decode(errors="replace")


@dataclass
class SetupReply:
    """The scale's answer to a settings request."""

    accepted: bool
    error_code: int | None
    message: str
    networks: list[str] = field(default_factory=list)


def parse_setup_reply(text: str) -> SetupReply:
    """Read the scale's reply. It looks like JSON but isn't always valid JSON.

    A failure looks like:
    {"networks": [], "error_code": 2,
     "error_msg": 'Selected network not found. Please try again.'}
    """
    code_match = re.search(r'"?error_code"?\s*:\s*(-?\d+)', text)
    code = int(code_match.group(1)) if code_match else None
    msg_match = re.search(r'"?error_msg"?\s*:\s*(["\'])(.*?)\1', text, re.DOTALL)
    message = msg_match.group(2).strip() if msg_match else ""
    networks: list[str] = []
    if block := re.search(r'"?networks"?\s*:\s*\[(.*?)\]', text, re.DOTALL):
        inner = block.group(1)
        networks = re.findall(r'"ssid"\s*:\s*"([^"]*)"', inner) or re.findall(r'"([^"]*)"', inner)
    return SetupReply(code in (None, 0), code, message, networks)


class Pairer:
    """Finds a scale in setup mode and gives it Wi-Fi settings."""

    def __init__(
        self,
        radio: Radio | None,
        access_point: AccessPoint,
        *,
        shares_radio: bool,
        send=send_wifi_settings,
        fetch_page=fetch_setup_page,
        sleep=None,
    ) -> None:
        self.radio = radio
        self.access_point = access_point
        self.shares_radio = shares_radio
        self._send = send
        self._fetch_page = fetch_page
        self._sleep = sleep or (lambda seconds: time.sleep(seconds))
        self.status = PairingStatus()
        # Called with the network name after a scale accepts its settings.
        self.on_paired = lambda ssid: None
        self._cancel = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._active = False
        self._bridge_hidden = False

    @property
    def busy(self) -> bool:
        """True from the start of pairing until the network is back up."""
        return self._active

    def start(self, ssid: str, password: str, timeout: float) -> None:
        with self._lock:
            if self.busy:
                raise BridgeError("Pairing is already in progress")
            if self.radio is None:
                raise BridgeError(
                    "There's no Wi-Fi adapter to pair with; see the app's log or the "
                    "Wi-Fi adapters settings in Home Assistant"
                )
            self._cancel.clear()
            self._active = True
            self.status = PairingStatus(
                state="searching",
                message="Looking for a scale in setup mode",
                target_ssid=ssid,
                started=time.time(),
            )
            self._thread = threading.Thread(
                target=self.run, args=(ssid, password, timeout), daemon=True
            )
            self._thread.start()

    def cancel(self) -> None:
        self._cancel.set()

    def _set(self, state: str, message: str) -> None:
        _LOGGER.info("Pairing: %s", message)
        self.status.state = state
        self.status.message = message
        if state in ("done", "error", "cancelled"):
            self.status.finished = time.time()

    def _make_station(self) -> tuple[Radio, bool]:
        assert self.radio is not None
        """Pick the interface that joins the scale's setup network.

        Returns it and whether it is a virtual interface we created. With a
        single adapter we try a virtual interface so the bridge network stays
        visible to the scale; if the driver can't do that, the adapter itself
        is used and the bridge network is off while pairing.
        """
        if not self.shares_radio:
            return self.radio, False
        try:
            return self.radio.add_station(STATION_INTERFACE), True
        except BridgeError as err:
            _LOGGER.warning(
                "Can't run a second interface on %s (%s); the bridge network will be "
                "off while pairing, so the scale may not find it. A second Wi-Fi adapter "
                "avoids this.",
                self.radio.interface,
                err,
            )
        self.access_point.stop()
        self._bridge_hidden = True
        return self.radio, False

    def run(self, ssid: str, password: str, timeout: float) -> None:
        """Pair one scale. Always leaves the access point running again."""
        self._active = True
        self._bridge_hidden = False
        station: Radio | None = None
        created = False
        try:
            station, created = self._make_station()
            station.prepare()
            found = self._find_scale(station, timeout)
            if found is None:
                return
            scale, channel = found
            self.status.scale = scale
            if (
                created
                and channel
                and channel != self.access_point.channel
                and self.access_point.running
            ):
                # One chip can only be on one channel: move the bridge network to
                # the scale's channel. The scale finds it by name, on any channel.
                self._set("joining", f"Moving the bridge network to channel {channel}")
                self.access_point.start(channel=channel)
            self._join(station, scale)
            station.add_address(SCALE_SETUP_CLIENT)
            self._log_setup_page()
            self._set("sending", f"Sending settings for {ssid!r} to {scale}")
            self._send_until_accepted(scale, ssid, password)
            self._set("done", f"{scale} accepted the settings for {ssid!r}")
            self.on_paired(ssid)
        except Exception as err:
            _LOGGER.exception("Pairing failed")
            self._set("error", str(err) or err.__class__.__name__)
        finally:
            if station is not None:
                station.disconnect()
                station.flush()
                if created:
                    station.delete()
            if self.shares_radio and not self.access_point.running:
                try:
                    self.access_point.start()
                except BridgeError as err:
                    _LOGGER.error("Could not restart the Wi-Fi network: %s", err)
            self._active = False

    def _find_scale(self, station: Radio, timeout: float) -> tuple[str, int | None] | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._cancel.is_set():
                self._set("cancelled", "Pairing was cancelled")
                return None
            scales = sorted({(s, ch) for s, ch in station.scan() if SCALE_SSID_RE.match(s)})
            if len(scales) > 1:
                _LOGGER.warning("Several scales in setup mode: %s; using %s", scales, scales[0])
            if scales:
                _LOGGER.info("Found %s on channel %s", *scales[0])
                return scales[0]
            self._sleep(3)
        self._set(
            "error",
            "No scale in setup mode was found. Take out a battery for 10 seconds, put it "
            "back, step on the scale, and try again once it shows SETUP ACTIVE.",
        )
        return None

    def _join(self, station: Radio, scale: str) -> None:
        self._set("joining", f"Joining {scale}")
        station.connect_open(scale)
        for _ in range(15):
            if station.connected_ssid() == scale:
                return
            self._sleep(1)
        raise BridgeError(f"Could not join {scale}'s setup network")

    def _log_setup_page(self) -> None:
        """Log what the scale's setup page offers, to learn how it works."""
        try:
            page = self._fetch_page()
        except (urllib.error.URLError, OSError, TimeoutError) as err:
            _LOGGER.info("Could not read the scale's setup page: %s", err)
            return
        paths = sorted(set(re.findall(r"/scale/[A-Za-z0-9_/]+", page)))
        params = sorted(set(re.findall(r"[?&]([A-Za-z_]+)=", page)))
        _LOGGER.info(
            "Scale setup page: %d bytes, paths %s, parameters %s", len(page), paths, params
        )
        _LOGGER.debug("Scale setup page:\n%s", page)

    def _send_until_accepted(self, scale: str, ssid: str, password: str) -> None:
        """Send the settings, retrying while the scale is still scanning."""
        last_reply: SetupReply | None = None
        network_errors = 0
        for attempt in range(1, 9):
            if self._cancel.is_set():
                raise BridgeError("Pairing was cancelled")
            try:
                raw = self._send(ssid, password)
            except (urllib.error.URLError, OSError, TimeoutError) as err:
                network_errors += 1
                if network_errors >= 4:
                    raise BridgeError(
                        f"The scale did not answer at {SCALE_SETUP_HOST}: {err}"
                    ) from err
                self._sleep(2)
                continue
            _LOGGER.info("Scale replied (attempt %d): %s", attempt, raw.replace("\n", " "))
            reply = parse_setup_reply(raw)
            if reply.accepted:
                return
            last_reply = reply
            if reply.error_code != SCALE_ERROR_NETWORK_NOT_FOUND:
                raise BridgeError(
                    f"{scale} refused the settings: {reply.message or 'no reason given'} "
                    f"(error {reply.error_code})"
                )
            # The scale scans for networks when asked; give it time and retry.
            self._set(
                "sending",
                f"{scale} can't see {ssid!r} yet (it sees: "
                f"{', '.join(reply.networks) or 'no networks'}); retrying",
            )
            self._sleep(5)

        seen = ", ".join(last_reply.networks) if last_reply else ""
        hint = (
            " The bridge network was off while pairing because this Wi-Fi adapter can't "
            "run two interfaces; a second Wi-Fi adapter (the pairing adapter option) "
            "fixes this."
            if self._bridge_hidden
            else " Check the network name, and that it's a 2.4 GHz network within range "
            "of the scale."
        )
        raise BridgeError(
            f"{scale} couldn't find the network {ssid!r} (it saw: {seen or 'no networks'})." + hint
        )


# --------------------------------------------------------------------------
# Security: the relay key, the scales allowed on the network, the firewall

# The scale's requests the relay passes on; Home Assistant serves nothing else
# for it. Anything more (other paths, "..", encoded characters) gets a 404.
SCALE_REQUEST_RE = re.compile(r"^/scale/(upload|register|validate)(\?[A-Za-z0-9=&%._~+-]*)?$")
RELAY_PATH_RE = re.compile(r"^/[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*$")
MAC_RE = re.compile(r"^[0-9a-f]{2}(:[0-9a-f]{2}){5}$")

# After a scale is paired to this network, the next new device that uploads a
# weigh-in within this time is added to the allowed scales.
LEARN_WINDOW = 60 * 60
# Changes to the Wi-Fi's MAC filter wait until the scale has been quiet this long,
# so a weigh-in isn't cut off by the network restarting.
ACL_QUIET_TIME = 90
# How often to retry a firewall that couldn't be set up (the network stays off).
FIREWALL_RETRY = 60

PROC_ARP = Path("/proc/net/arp")


def normalize_mac(value: str) -> str | None:
    """``20F85E0A1B2C`` or ``20-f8-...`` as ``20:f8:5e:0a:1b:2c``; None if invalid."""
    digits = re.sub(r"[^0-9A-Fa-f]", "", value or "")
    if len(digits) != 12:
        return None
    return ":".join(digits[i : i + 2] for i in range(0, 12, 2)).lower()


class ScaleGate:
    """Decides which devices on the scale's network the relay answers.

    * The relay key: a secret path prefix from the Aria Reborn integration.
      Requests are relayed to it instead of the public ``/scale/*`` routes.
    * The allowed scales: MAC addresses. While none are known (after an
      upgrade) or for an hour after pairing a scale to this network, the next
      device to upload a valid weigh-in is added ("learning"). MAC addresses can
      be copied, so this is a second layer behind the Wi-Fi password.
    """

    def __init__(self, data_dir: Path, arp_file: Path = PROC_ARP, clock=time.time) -> None:
        self._relay_file = data_dir / "relay.json"
        self._scales_file = data_dir / "scales.json"
        self._arp_file = arp_file
        self._clock = clock
        self._lock = threading.RLock()
        self.interface: str | None = None
        self.lease_file: Path | None = None
        self.last_request = -float("inf")
        self.relay_path: str | None = None
        self.allowed: dict[str, dict[str, Any]] = {}
        self.learn_until: float | None = None
        self._load()

    # -- storage ------------------------------------------------------------

    def _load(self) -> None:
        try:
            relay = json.loads(self._relay_file.read_text())
            path = relay.get("path")
            if isinstance(path, str) and RELAY_PATH_RE.fullmatch(path):
                self.relay_path = path
        except (OSError, ValueError, AttributeError):
            pass
        try:
            scales = json.loads(self._scales_file.read_text())
            for mac, info in dict(scales.get("allowed", {})).items():
                if (norm := normalize_mac(mac)) is not None:
                    self.allowed[norm] = dict(info) if isinstance(info, dict) else {}
            until = scales.get("learn_until")
            self.learn_until = float(until) if until else None
        except (OSError, ValueError, AttributeError, TypeError):
            pass

    def _save_scales(self) -> None:
        data = {"allowed": self.allowed, "learn_until": self.learn_until}
        try:
            self._scales_file.write_text(json.dumps(data, indent=2))
        except OSError as err:
            _LOGGER.warning("Could not save the allowed scales: %s", err)

    # -- relay key ----------------------------------------------------------

    def set_relay_path(self, path: Any) -> bool:
        """Store the relay path from Home Assistant. Returns whether it changed."""
        if not isinstance(path, str) or not RELAY_PATH_RE.fullmatch(path) or len(path) > 200:
            raise BridgeError("invalid relay path")
        with self._lock:
            if path == self.relay_path:
                return False
            self.relay_path = path
            try:
                self._relay_file.write_text(json.dumps({"path": path}))
            except OSError as err:
                _LOGGER.warning("Could not save the relay key: %s", err)
            _LOGGER.info("Received the relay key from Home Assistant")
            return True

    # -- allowed scales -----------------------------------------------------

    @property
    def learning(self) -> bool:
        with self._lock:
            if not self.allowed:
                return True
            return self.learn_until is not None and self._clock() < self.learn_until

    def open_learning(self, seconds: float = LEARN_WINDOW) -> None:
        with self._lock:
            self.learn_until = self._clock() + seconds
            self._save_scales()
        _LOGGER.info(
            "The next new scale to weigh in within %d minutes will be allowed", seconds // 60
        )

    def is_allowed(self, mac: str | None) -> bool:
        with self._lock:
            if self.learning:
                return True
            return mac is not None and mac in self.allowed

    def learn(self, mac: str | None) -> bool:
        """Remember a device that uploaded a valid weigh-in, if learning."""
        if mac is None:
            return False
        with self._lock:
            if mac in self.allowed:
                self.allowed[mac]["last_seen"] = int(self._clock())
                self._save_scales()
                return False
            if not self.learning:
                return False
            now = int(self._clock())
            self.allowed[mac] = {"added": now, "last_seen": now}
            self.learn_until = None
            self._save_scales()
        _LOGGER.info("Scale %s is now allowed on the network; other devices are turned away", mac)
        return True

    def keep_only(self, macs: list[Any]) -> None:
        """Forget every allowed scale not in ``macs``."""
        keep = {normalize_mac(str(m)) for m in macs}
        with self._lock:
            self.allowed = {m: info for m, info in self.allowed.items() if m in keep}
            self._save_scales()
        _LOGGER.info(
            "Allowed scales: %s", ", ".join(sorted(self.allowed)) or "none; learning the next one"
        )

    def acl(self) -> list[str] | None:
        """MACs for the Wi-Fi's filter, or None to let any device join (learning)."""
        with self._lock:
            return None if self.learning else sorted(self.allowed)

    def info(self) -> dict[str, Any]:
        with self._lock:
            return {
                "allowed": [{"mac": mac, **info} for mac, info in sorted(self.allowed.items())],
                "learning": self.learning,
                "learn_until": self.learn_until if self.allowed else None,
                "relay": self.relay_path is not None,
            }

    # -- who is asking ------------------------------------------------------

    def client_mac(self, ip: str) -> str | None:
        """The MAC address behind an IP on the scale's network.

        The kernel's neighbour table shows the device that actually answers for
        the address; DHCP leases are only a fallback.
        """
        interface = self.interface
        try:
            lines = self._arp_file.read_text().splitlines()[1:]
        except OSError:
            lines = []
        for line in lines:
            parts = line.split()
            if len(parts) >= 6 and parts[0] == ip and parts[5] == interface:
                mac = normalize_mac(parts[3])
                if mac and mac != "00:00:00:00:00:00":
                    return mac
        if self.lease_file is not None:
            try:
                for line in self.lease_file.read_text().splitlines():
                    parts = line.split()
                    if len(parts) >= 3 and parts[2] == ip:
                        return normalize_mac(parts[1])
            except OSError:
                pass
        return None


class Firewall:
    """Keeps devices on the scale's network to DHCP, DNS and the relay.

    Everything lives in one nftables table of our own, ``inet aria_bridge``, so
    Home Assistant's and Docker's rules are never touched; stopping deletes the
    table. Where nftables isn't available, iptables chains of our own
    (ARIA_BRIDGE_*) are used, with a single jump from INPUT and FORWARD each.
    """

    TABLE = "aria_bridge"
    CHAIN_IN = "ARIA_BRIDGE_IN"
    CHAIN_FWD = "ARIA_BRIDGE_FWD"

    def __init__(self, runner: Runner, run_dir: Path) -> None:
        self.runner = runner
        self.run_dir = run_dir
        self.backend: str | None = None
        self.interface: str | None = None
        self.error: str | None = None
        self.failed_at = float("-inf")

    def ruleset(self, interface: str) -> str:
        """The nftables table. Re-applying it replaces the old one atomically."""
        return f"""table inet {self.TABLE}
delete table inet {self.TABLE}
table inet {self.TABLE} {{
    chain input {{
        type filter hook input priority -5; policy accept;
        iifname "{interface}" jump from_scale_network
        iifname != {{ "{interface}", "lo" }} ip daddr {AP_NETWORK} drop
    }}
    chain from_scale_network {{
        udp dport 67 accept
        ip daddr {AP_ADDRESS} udp dport 53 accept
        ip daddr {AP_ADDRESS} tcp dport {{ 53, 80 }} accept
        drop
    }}
    chain forward {{
        type filter hook forward priority -5; policy accept;
        iifname "{interface}" drop
        oifname "{interface}" drop
        ip saddr {AP_NETWORK} drop
        ip daddr {AP_NETWORK} drop
    }}
}}
"""

    def iptables_rules(self, interface: str) -> list[tuple[str, ...]]:
        net, addr = str(AP_NETWORK), AP_ADDRESS
        i, f = self.CHAIN_IN, self.CHAIN_FWD
        v4 = [
            ("-A", i, "-i", "lo", "-j", "RETURN"),
            ("-A", i, "-i", interface, "-p", "udp", "--dport", "67", "-j", "RETURN"),
            ("-A", i, "-i", interface, "-d", addr, "-p", "udp", "--dport", "53", "-j", "RETURN"),
            ("-A", i, "-i", interface, "-d", addr, "-p", "tcp", "--dport", "53", "-j", "RETURN"),
            ("-A", i, "-i", interface, "-d", addr, "-p", "tcp", "--dport", "80", "-j", "RETURN"),
            ("-A", i, "-i", interface, "-j", "DROP"),
            ("-A", i, "-d", net, "-j", "DROP"),
            ("-A", f, "-i", interface, "-j", "DROP"),
            ("-A", f, "-o", interface, "-j", "DROP"),
            ("-A", f, "-s", net, "-j", "DROP"),
            ("-A", f, "-d", net, "-j", "DROP"),
        ]
        v6 = [
            ("-A", i, "-i", interface, "-j", "DROP"),
            ("-A", f, "-i", interface, "-j", "DROP"),
            ("-A", f, "-o", interface, "-j", "DROP"),
        ]
        return [("iptables", *r) for r in v4] + [("ip6tables", *r) for r in v6]

    def apply(self, interface: str) -> None:
        """Put the rules in place for this interface. Never raises."""
        self.interface = interface
        try:
            conf = self.run_dir / "firewall.nft"
            conf.write_text(self.ruleset(interface))
            self.runner.run("nft", "-f", str(conf))
            self.backend, self.error = "nftables", None
        except (BridgeError, OSError) as nft_err:
            try:
                self._apply_iptables(interface)
                self.backend, self.error = "iptables", None
            except (BridgeError, OSError) as ipt_err:
                self.backend = None
                error = (
                    "Could not set up the firewall for the scale's network "
                    f"(nftables: {nft_err}; iptables: {ipt_err})"
                )
                self.failed_at = time.monotonic()
                # Retries fail the same way: log it once, not every minute.
                if error != self.error:
                    _LOGGER.error(
                        "%s. The scale's Wi-Fi network stays off until this is fixed; "
                        "retrying every %d seconds.",
                        error,
                        FIREWALL_RETRY,
                    )
                self.error = error
                return
        _LOGGER.info(
            "Firewall (%s): devices on %s may only use DHCP, DNS and the scale relay",
            self.backend,
            interface,
        )

    def _apply_iptables(self, interface: str) -> None:
        self._remove_iptables()
        for tool in ("iptables", "ip6tables"):
            for chain in (self.CHAIN_IN, self.CHAIN_FWD):
                self.runner.run(tool, "-N", chain)
        for rule in self.iptables_rules(interface):
            self.runner.run(*rule)
        for tool in ("iptables", "ip6tables"):
            self.runner.run(tool, "-I", "INPUT", "1", "-j", self.CHAIN_IN)
            self.runner.run(tool, "-I", "FORWARD", "1", "-j", self.CHAIN_FWD)

    def _remove_iptables(self) -> None:
        for tool in ("iptables", "ip6tables"):
            for parent, chain in (("INPUT", self.CHAIN_IN), ("FORWARD", self.CHAIN_FWD)):
                # Remove every jump we added, however many there are.
                for _ in range(10):
                    try:
                        self.runner.run(tool, "-D", parent, "-j", chain)
                    except (BridgeError, OSError):
                        break
                self.runner.run(tool, "-F", chain, check=False)
                self.runner.run(tool, "-X", chain, check=False)

    def remove(self) -> None:
        """Delete our rules, and only ours."""
        if self.backend == "nftables":
            self.runner.run("nft", "delete", "table", "inet", self.TABLE, check=False)
        elif self.backend == "iptables":
            self._remove_iptables()
        if self.backend:
            _LOGGER.info("Firewall rules for the scale's network removed")
        self.backend = None

    def info(self) -> dict[str, Any]:
        return {"active": self.backend is not None, "backend": self.backend, "error": self.error}


# --------------------------------------------------------------------------
# HTTP: the scale-facing proxy and the integration-facing API


class _FreebindServer(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self) -> None:
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            self.socket.setsockopt(socket.IPPROTO_IP, IP_FREEBIND, 1)
        except OSError:
            pass
        super().server_bind()


def make_proxy_handler(
    upstream: str, gate: ScaleGate | None = None
) -> type[BaseHTTPRequestHandler]:
    """Relay the scale's /scale/* requests to Home Assistant.

    With a gate, only devices on the scale's network, and only allowed scales,
    get an answer; everything else gets a 404. Requests go to the integration's
    secret relay path once it has been received, and no header from the client
    is passed on except Content-Type.
    """
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE  # Home Assistant on this same machine
    base = upstream.rstrip("/")
    warned: set[str] = set()

    def warn_once(key: str, message: str, *args: Any) -> None:
        if key not in warned:
            warned.add(key)
            _LOGGER.warning(message, *args)

    class ProxyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "AriaBridge"

        def _send(self, url: str, body: bytes | None) -> tuple[int, bytes, str]:
            request = urllib.request.Request(url, data=body, method=self.command)
            if body is not None:
                request.add_header(
                    "Content-Type",
                    self.headers.get("Content-Type", "application/octet-stream"),
                )
            try:
                with urllib.request.urlopen(request, timeout=15, context=context) as resp:
                    return (
                        resp.status,
                        resp.read(),
                        resp.headers.get("Content-Type", "application/octet-stream"),
                    )
            except urllib.error.HTTPError as err:
                return err.code, err.read(), err.headers.get("Content-Type", "text/plain")
            except (urllib.error.URLError, OSError) as err:
                _LOGGER.warning("Home Assistant unreachable at %s: %s", upstream, err)
                return HTTPStatus.BAD_GATEWAY, b"", "text/plain"

        def _forward(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 65536:
                self.close_connection = True
                self._reply(HTTPStatus.NOT_FOUND, b"", "text/plain")
                return
            body = self.rfile.read(length) if length else None
            match = SCALE_REQUEST_RE.fullmatch(self.path)
            if match is None:
                self._reply(HTTPStatus.NOT_FOUND, b"", "text/plain")
                return
            mac = None
            if gate is not None:
                client = self.client_address[0]
                try:
                    on_network = ipaddress.ip_address(client) in AP_NETWORK
                except ValueError:
                    on_network = False
                if not on_network:
                    _LOGGER.warning("Turned away %s: not on the scale's network", client)
                    self._reply(HTTPStatus.NOT_FOUND, b"", "text/plain")
                    return
                mac = gate.client_mac(client)
                if not gate.is_allowed(mac):
                    _LOGGER.warning(
                        "Turned away %s (%s): not an allowed scale. To add a new scale, "
                        "pair it from Home Assistant",
                        client,
                        mac or "unknown MAC",
                    )
                    self._reply(HTTPStatus.NOT_FOUND, b"", "text/plain")
                    return
                gate.last_request = time.monotonic()

            relay = gate.relay_path if gate is not None else None
            if relay:
                status, data, content_type = self._send(base + relay + self.path, body)
                if status == HTTPStatus.NOT_FOUND:
                    # Home Assistant doesn't know this key (an older integration, or
                    # a new key not received yet): try the old public route.
                    warn_once(
                        "relay404",
                        "Home Assistant didn't accept the relay key; using /scale/ directly. "
                        "Update the Aria Reborn integration if this keeps happening.",
                    )
                    status, data, content_type = self._send(base + self.path, body)
            else:
                warn_once(
                    "norelay",
                    "No relay key from the Aria Reborn integration yet; using /scale/ "
                    "directly. Update the integration to 0.4.0 or later.",
                )
                status, data, content_type = self._send(base + self.path, body)

            if (
                gate is not None
                and status == HTTPStatus.OK
                and match.group(1) == "upload"
                and self.command == "POST"
            ):
                gate.learn(mac)
            self._reply(status, data, content_type)

        def _reply(self, status: int, data: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _not_found(self) -> None:
            self.close_connection = True
            self._reply(HTTPStatus.NOT_FOUND, b"", "text/plain")

        do_GET = do_POST = _forward
        do_PUT = do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = _not_found

        def log_message(self, fmt: str, *args: Any) -> None:
            _LOGGER.info("Scale %s: %s", self.client_address[0], fmt % args)

    return ProxyHandler


class Bridge:
    """Ties the pieces together, and picks the Wi-Fi adapters to use."""

    def __init__(
        self,
        options: Options,
        password: str,
        runner: Runner,
        run_dir: Path,
        data_dir: Path | None = None,
        sys_net: Path = SYS_NET,
        arp_file: Path = PROC_ARP,
    ) -> None:
        self.options = options
        self.password = password
        self.runner = runner
        self.sys_net = sys_net
        self.choice_file = (data_dir or run_dir) / "adapters.json"
        self.choice = AdapterChoice.load(self.choice_file)
        self.adapters: list[Adapter] = []
        self.selection: Selection | None = None
        self.ap_radio: Radio | None = None
        self.pair_radio: Radio | None = None
        self.gate = ScaleGate(data_dir or run_dir, arp_file=arp_file)
        self.firewall = Firewall(runner, run_dir)
        self.access_point = AccessPoint(
            runner, None, options, password, run_dir, firewall=self.firewall, acl=self.gate.acl
        )
        self.gate.lease_file = self.access_point.lease_file
        self.pairer = Pairer(None, self.access_point, shares_radio=True)
        self.pairer.on_paired = self._paired
        self._lock = threading.RLock()
        self._last_report: tuple[Any, ...] | None = None

    # -- adapters -----------------------------------------------------------

    @property
    def _ours(self) -> frozenset[str]:
        return frozenset(r.interface for r in (self.ap_radio, self.pair_radio) if r)

    def use(self, interface: str | None, pairing_interface: str | None = None) -> bool:
        """Run the network on these interfaces, moving it off the old ones.

        Returns whether anything changed. The network isn't started here.
        """
        pair_name = (pairing_interface or interface) if interface else None
        with self._lock:
            current = (
                self.ap_radio.interface if self.ap_radio else None,
                self.pair_radio.interface if self.pair_radio else None,
            )
            if current == (interface, pair_name):
                return False
            self.access_point.stop()
            for name in self._ours - {interface, pair_name}:
                Radio(self.runner, name).give_back_to_networkmanager()
            self.ap_radio = Radio(self.runner, interface) if interface else None
            if pair_name is None or pair_name == interface:
                self.pair_radio = self.ap_radio
            else:
                self.pair_radio = Radio(self.runner, pair_name)
            for radio in {r.interface: r for r in (self.ap_radio, self.pair_radio) if r}.values():
                radio.take_from_networkmanager()
            self.access_point.radio = self.ap_radio
            self.gate.interface = interface
            self.pairer.radio = self.pair_radio
            self.pairer.shares_radio = self.pair_radio is self.ap_radio
            return True

    def refresh(self) -> Selection | None:
        """Find the adapters, pick the ones to use, and (re)start the network."""
        with self._lock:
            if self.pairer.busy:
                return self.selection
            self.adapters = discover_adapters(self.runner, self.sys_net, self._ours)
            selection = select_adapters(self.adapters, self.options, self.choice)
            self.selection = selection

            remembered = dict(self.choice.remembered)
            if selection.ap_automatic and selection.ap:
                remembered["interface"] = selection.ap.mac
            if selection.pair_automatic and selection.pair:
                remembered["pairing_interface"] = selection.pair.mac
            if remembered != self.choice.remembered:
                self.choice.remembered = remembered
                self._save_choice()

            self._report(selection)
            self.use(
                selection.ap.name if selection.ap else None,
                selection.pair.name if selection.pair else None,
            )
            if self.ap_radio is not None and not self.access_point.running:
                try:
                    self.access_point.start()
                except FirewallError:
                    pass  # already logged by the firewall
                except BridgeError as err:
                    _LOGGER.error("%s", err)
            return selection

    def check(self) -> None:
        """Called every few seconds: follow adapters coming and going."""
        if self.pairer.busy:
            return
        gone = [
            r.interface
            for r in (self.ap_radio, self.pair_radio)
            if r is not None and not (self.sys_net / r.interface).exists()
        ]
        if gone:
            _LOGGER.warning("Wi-Fi adapter %s was removed", ", ".join(sorted(set(gone))))
        if self.ap_radio is None or gone:
            self.refresh()
        elif not self.access_point.running:
            if self.firewall.error:
                # Fail closed: the network stays off; retry now and then.
                if time.monotonic() - self.firewall.failed_at < FIREWALL_RETRY:
                    return
            else:
                _LOGGER.warning("Wi-Fi network stopped unexpectedly; restarting it")
            try:
                self.access_point.start()
            except FirewallError:
                pass  # already logged by the firewall
            except BridgeError as err:
                _LOGGER.error("%s", err)
        else:
            self.apply_acl()

    def apply_acl(self, force: bool = False) -> bool:
        """Restart the network if the allowed scales changed and the scale is quiet."""
        with self._lock:
            if self.pairer.busy or not self.access_point.running:
                return False
            wanted = self.gate.acl()
            if wanted == self.access_point.applied_acl:
                return False
            # Letting a new scale in (after pairing) can't wait; shutting the
            # door waits until no weigh-in is being sent.
            quiet = time.monotonic() - self.gate.last_request >= ACL_QUIET_TIME
            if not (quiet or force or wanted is None):
                return False
            _LOGGER.info("Updating the Wi-Fi's list of allowed scales")
            try:
                self.access_point.start()
            except FirewallError:
                pass  # already logged by the firewall
            except BridgeError as err:
                _LOGGER.error("%s", err)
            return True

    def _paired(self, ssid: str) -> None:
        if ssid == self.options.ssid:
            self.gate.open_learning()

    def _save_choice(self) -> None:
        try:
            self.choice.save(self.choice_file)
        except OSError as err:
            _LOGGER.warning("Could not save the adapter choice: %s", err)

    def _report(self, selection: Selection) -> None:
        """Log the adapters and the choice, when either changes."""
        report = (
            tuple((a.name, a.mac, a.problem) for a in self.adapters),
            selection.ap.name if selection.ap else None,
            selection.pair.name if selection.pair else None,
            selection.error,
            tuple(selection.notes),
        )
        if report == self._last_report:
            return
        self._last_report = report
        for adapter in self.adapters:
            _LOGGER.info(
                "Wi-Fi adapter %s (%s): %s",
                adapter.label,
                adapter.mac,
                adapter.problem or adapter.reserved or "free",
            )
        for note in selection.notes:
            _LOGGER.warning("%s", note)
        if selection.error:
            _LOGGER.error("%s", selection.error)
            return
        assert selection.ap is not None
        how = "chosen automatically" if selection.ap_automatic else "as configured"
        _LOGGER.info("Running the scale's network on %s (%s)", selection.ap.label, how)
        if selection.pair:
            _LOGGER.info("Pairing with %s, so the network stays up", selection.pair.label)

    def adapters_info(self, rediscover: bool = True) -> dict[str, Any]:
        """The adapters and the choices, for the integration's settings."""
        with self._lock:
            if rediscover and not self.pairer.busy:
                self.adapters = discover_adapters(self.runner, self.sys_net, self._ours)
            selection = self.selection
            return {
                "adapters": [a.as_dict() for a in self.adapters],
                "app_setting": {
                    "interface": self.options.interface,
                    "pairing_interface": self.options.pairing_interface or "auto",
                },
                "choice": {
                    "interface": self.choice.interface,
                    "pairing_interface": self.choice.pairing_interface,
                },
                "active": {
                    "interface": self.ap_radio.interface if self.ap_radio else None,
                    "pairing_interface": (
                        self.pair_radio.interface
                        if self.pair_radio is not None and self.pair_radio is not self.ap_radio
                        else None
                    ),
                },
                "automatic": {
                    "interface": bool(selection and selection.ap_automatic),
                    "pairing_interface": bool(selection and selection.pair_automatic),
                },
                "running": self.access_point.running,
                "error": (selection.error if selection else None) or self.access_point.error,
                "notes": list(selection.notes) if selection else [],
            }

    def choose_adapters(self, request: dict[str, Any]) -> dict[str, Any]:
        """Save the adapters chosen in Home Assistant and switch to them."""
        with self._lock:
            if self.pairer.busy:
                raise BridgeError("A scale is being paired; try again when it's finished")
            self.adapters = discover_adapters(self.runner, self.sys_net, self._ours)

            def resolve(value: Any, allowed: tuple[str, ...]) -> str:
                value = str(value or "app")
                if value in allowed:
                    return value
                adapter = _find(self.adapters, value)
                if adapter is None:
                    raise BridgeError(f"Wi-Fi adapter {value} was not found")
                if not adapter.usable:
                    raise BridgeError(f"{adapter.name} {adapter.problem}")
                return adapter.mac

            interface = resolve(request.get("interface"), ("app",))
            pairing = resolve(request.get("pairing_interface"), ("app", "same"))
            if pairing not in ("app", "same") and pairing == interface:
                pairing = "same"
            self.choice.interface = interface
            self.choice.pairing_interface = pairing
            self._save_choice()
            _LOGGER.info(
                "Adapter choice from Home Assistant: network %s, pairing %s", interface, pairing
            )
            self.refresh()
            return self.adapters_info(rediscover=False)

    # -- status and pairing -------------------------------------------------

    def security(self) -> dict[str, Any]:
        return {"firewall": self.firewall.info(), "scales": self.gate.info()}

    def set_relay(self, request: dict[str, Any]) -> dict[str, Any]:
        self.gate.set_relay_path(request.get("path"))
        return {"ok": True, **self.security()}

    def set_scales(self, request: dict[str, Any]) -> dict[str, Any]:
        keep = request.get("keep")
        if not isinstance(keep, list):
            raise BridgeError("keep must be a list of MAC addresses")
        self.gate.keep_only(keep)
        if request.get("learn"):
            self.gate.open_learning()
        return self.security()

    def status(self) -> dict[str, Any]:
        selection = self.selection
        return {
            "version": 3,
            "network": {
                "ssid": self.options.ssid,
                "password": self.password,
                "interface": self.ap_radio.interface if self.ap_radio else None,
                "pairing_interface": self.pair_radio.interface if self.pair_radio else None,
                "running": self.access_point.running,
                "error": (selection.error if selection else None) or self.access_point.error,
                "clients": self.access_point.clients(),
            },
            "pairing": asdict(self.pairer.status),
            "security": self.security(),
        }

    def start_pairing(self, request: dict[str, Any]) -> None:
        ssid = request.get("ssid") or self.options.ssid
        password = request.get("password")
        if password is None:
            password = self.password if ssid == self.options.ssid else ""
        timeout = float(request.get("timeout", 120))
        self.pairer.start(ssid, password, timeout)


def make_api_handler(bridge: Bridge) -> type[BaseHTTPRequestHandler]:
    """JSON API for the Aria Reborn integration."""

    class ApiHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _json(self, status: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if self.path == "/status":
                self._json(HTTPStatus.OK, bridge.status())
            elif self.path == "/adapters":
                self._json(HTTPStatus.OK, bridge.adapters_info())
            elif self.path == "/scales":
                self._json(HTTPStatus.OK, bridge.security())
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid JSON"})
                return
            if not isinstance(body, dict):
                self._json(HTTPStatus.BAD_REQUEST, {"error": "expected a JSON object"})
                return
            if self.path == "/pair":
                try:
                    bridge.start_pairing(body)
                except BridgeError as err:
                    self._json(HTTPStatus.CONFLICT, {"error": str(err)})
                    return
                self._json(HTTPStatus.ACCEPTED, bridge.status())
            elif self.path == "/pair/cancel":
                bridge.pairer.cancel()
                self._json(HTTPStatus.OK, bridge.status())
            elif self.path == "/adapters":
                try:
                    self._json(HTTPStatus.OK, bridge.choose_adapters(body))
                except BridgeError as err:
                    self._json(HTTPStatus.CONFLICT, {"error": str(err)})
            elif self.path == "/relay":
                try:
                    self._json(HTTPStatus.OK, bridge.set_relay(body))
                except BridgeError as err:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": str(err)})
            elif self.path == "/scales":
                try:
                    self._json(HTTPStatus.OK, bridge.set_scales(body))
                except BridgeError as err:
                    self._json(HTTPStatus.BAD_REQUEST, {"error": str(err)})
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def log_message(self, fmt: str, *args: Any) -> None:
            _LOGGER.debug("API: %s", fmt % args)

    return ApiHandler


def serve(server: ThreadingHTTPServer) -> threading.Thread:
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return thread


# --------------------------------------------------------------------------
# Entry point


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S"
    )
    options = Options.load(Path("/data/options.json"))
    try:
        options.validate()
    except BridgeError as err:
        _LOGGER.error("Invalid configuration: %s", err)
        raise SystemExit(1) from err

    run_dir = Path("/tmp/aria-bridge")
    run_dir.mkdir(exist_ok=True)
    data_dir = Path("/data")
    password = load_or_create_password(options, data_dir)
    runner = Runner()
    bridge = Bridge(options, password, runner, run_dir, data_dir)

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())

    # The API runs even without a usable adapter, so Home Assistant can show
    # the adapters and why none could be used.
    proxy = _FreebindServer(
        (AP_ADDRESS, 80), make_proxy_handler(options.home_assistant_url, bridge.gate)
    )
    api = _FreebindServer((API_HOST, API_PORT), make_api_handler(bridge))
    serve(proxy)
    serve(api)

    try:
        bridge.refresh()
        if bridge.access_point.running:
            _LOGGER.info(
                "Ready. Pair a scale from Home Assistant: Settings > Devices & services > "
                "Aria Reborn > Configure > Pair a scale."
            )
        else:
            _LOGGER.warning(
                "Waiting for a usable Wi-Fi adapter. Choose one under Settings > Devices "
                "& services > Aria Reborn > Configure > Wi-Fi adapters, or plug one in."
            )
        while not stop.wait(10):
            bridge.check()
    finally:
        _LOGGER.info("Stopping")
        bridge.pairer.cancel()
        bridge.access_point.stop()
        proxy.shutdown()
        api.shutdown()
        bridge.use(None)
        bridge.firewall.remove()


if __name__ == "__main__":
    main()

"""Aria Reborn Wi-Fi Bridge: a private Wi-Fi network for a Fitbit Aria scale.

Runs on Home Assistant OS as an add-on with host networking. It:

* runs an access point (hostapd) that only the scale joins,
* answers DHCP and DNS on it (dnsmasq), sending every name, including
  www.fitbit.com, to the bridge itself,
* forwards the scale's ``/scale/*`` requests to Home Assistant,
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

API_HOST = "127.0.0.1"
API_PORT = 8732

IP_FREEBIND = 15  # Linux: bind to an address the interface doesn't have yet.


class BridgeError(Exception):
    """A problem worth showing to the user."""


# --------------------------------------------------------------------------
# Options


@dataclass
class Options:
    """Add-on options, from /data/options.json."""

    ssid: str = "AriaBridge"
    password: str = ""
    country: str = "US"
    channel: int = 6
    interface: str = "wlan0"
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
        if self.pairing_interface == self.interface:
            self.pairing_interface = ""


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


def hostapd_config(
    options: Options, password: str, interface: str, channel: int | None = None
) -> str:
    """Configuration for the scale's access point."""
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
        self, runner: Runner, radio: Radio, options: Options, password: str, run_dir: Path
    ) -> None:
        self.runner = runner
        self.radio = radio
        self.options = options
        self.password = password
        self.run_dir = run_dir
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
        iface = self.radio.interface
        self.radio.prepare()
        self.radio.add_address(f"{AP_ADDRESS}/{AP_NETWORK.prefixlen}")
        hostapd_conf = self.run_dir / "hostapd.conf"
        hostapd_conf.write_text(hostapd_config(self.options, self.password, iface, self.channel))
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
            "Wi-Fi network %r is up on %s, channel %s", self.options.ssid, iface, self.channel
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
        radio: Radio,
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


def make_proxy_handler(upstream: str) -> type[BaseHTTPRequestHandler]:
    """Forward the scale's /scale/* requests to Home Assistant."""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE  # Home Assistant on this same machine

    class ProxyHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "AriaBridge"

        def _forward(self) -> None:
            if not self.path.startswith("/scale/"):
                self._reply(HTTPStatus.NOT_FOUND, b"", "text/plain")
                return
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else None
            request = urllib.request.Request(
                upstream.rstrip("/") + self.path, data=body, method=self.command
            )
            if body is not None:
                request.add_header(
                    "Content-Type",
                    self.headers.get("Content-Type", "application/octet-stream"),
                )
            try:
                with urllib.request.urlopen(request, timeout=15, context=context) as resp:
                    status, data = resp.status, resp.read()
                    content_type = resp.headers.get("Content-Type", "application/octet-stream")
            except urllib.error.HTTPError as err:
                status, data = err.code, err.read()
                content_type = err.headers.get("Content-Type", "text/plain")
            except (urllib.error.URLError, OSError) as err:
                _LOGGER.warning("Home Assistant unreachable at %s: %s", upstream, err)
                status, data, content_type = HTTPStatus.BAD_GATEWAY, b"", "text/plain"
            self._reply(status, data, content_type)

        def _reply(self, status: int, data: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = _forward

        def log_message(self, fmt: str, *args: Any) -> None:
            _LOGGER.info("Scale %s: %s", self.client_address[0], fmt % args)

    return ProxyHandler


class Bridge:
    """Ties the pieces together."""

    def __init__(self, options: Options, password: str, runner: Runner, run_dir: Path) -> None:
        self.options = options
        self.password = password
        self.ap_radio = Radio(runner, options.interface)
        self.pair_radio = (
            Radio(runner, options.pairing_interface) if options.pairing_interface else self.ap_radio
        )
        self.access_point = AccessPoint(runner, self.ap_radio, options, password, run_dir)
        self.pairer = Pairer(
            self.pair_radio,
            self.access_point,
            shares_radio=self.pair_radio is self.ap_radio,
        )

    def status(self) -> dict[str, Any]:
        return {
            "version": 1,
            "network": {
                "ssid": self.options.ssid,
                "password": self.password,
                "interface": self.options.interface,
                "pairing_interface": self.pair_radio.interface,
                "running": self.access_point.running,
                "error": self.access_point.error,
                "clients": self.access_point.clients(),
            },
            "pairing": asdict(self.pairer.status),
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
            else:
                self._json(HTTPStatus.NOT_FOUND, {"error": "not found"})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                self._json(HTTPStatus.BAD_REQUEST, {"error": "invalid JSON"})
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
    password = load_or_create_password(options, Path("/data"))
    runner = Runner()
    bridge = Bridge(options, password, runner, run_dir)

    radios = {
        bridge.ap_radio.interface: bridge.ap_radio,
        bridge.pair_radio.interface: bridge.pair_radio,
    }
    for radio in radios.values():
        if not radio.exists():
            _LOGGER.error(
                "Wi-Fi interface %s was not found. Check the interface option; "
                "a USB adapter is usually wlan1.",
                radio.interface,
            )
            raise SystemExit(1)
        foreign = [
            a for a in radio.ipv4_addresses() if ipaddress.ip_interface(a).ip not in AP_NETWORK
        ]
        if foreign:
            _LOGGER.error(
                "%s is in use as a network connection (%s). Aria Reborn Wi-Fi Bridge needs a Wi-Fi "
                "adapter Home Assistant isn't using: connect Home Assistant by Ethernet "
                "and turn off its Wi-Fi under Settings > System > Network, or use a USB "
                "Wi-Fi adapter.",
                radio.interface,
                ", ".join(foreign),
            )
            raise SystemExit(1)

    for radio in radios.values():
        radio.take_from_networkmanager()

    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())

    proxy = _FreebindServer((AP_ADDRESS, 80), make_proxy_handler(options.home_assistant_url))
    api = _FreebindServer((API_HOST, API_PORT), make_api_handler(bridge))
    serve(proxy)
    serve(api)

    try:
        bridge.access_point.start()
        _LOGGER.info(
            "Ready. Pair a scale from Home Assistant: Settings > Devices & services > "
            "Aria Reborn > Configure > Pair a scale."
        )
        while not stop.wait(10):
            # Restart the network if hostapd or dnsmasq died (not while pairing).
            if not bridge.pairer.busy and not bridge.access_point.running:
                _LOGGER.warning("Wi-Fi network stopped unexpectedly; restarting it")
                try:
                    bridge.access_point.start()
                except BridgeError as err:
                    _LOGGER.error("%s", err)
    except BridgeError as err:
        _LOGGER.error("%s", err)
        raise SystemExit(1) from err
    finally:
        _LOGGER.info("Stopping")
        bridge.pairer.cancel()
        bridge.access_point.stop()
        proxy.shutdown()
        api.shutdown()
        for radio in radios.values():
            radio.give_back_to_networkmanager()


if __name__ == "__main__":
    main()

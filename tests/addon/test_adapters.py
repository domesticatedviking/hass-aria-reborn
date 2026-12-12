"""Tests for finding, choosing and switching Wi-Fi adapters in the bridge."""

from __future__ import annotations

import http.client
import json
from pathlib import Path

from .test_bridge import FakeRunner, _start, bridge, no_sleep  # noqa: F401 (autouse fixture)

PHY_AP = """Wiphy phy{n}
\tmax # scan SSIDs: 4
\tSupported interface modes:
\t\t * IBSS
\t\t * managed
\t\t * AP
\t\t * AP/VLAN
\t\t * monitor
\tBand 1:
\t\tFrequencies:
\t\t\t* 2412.0 MHz [1] (20.0 dBm)
\t\t\t* 2417.0 MHz [2] (20.0 dBm)
\tsoftware interface modes (can always be added):
\t\t * AP/VLAN
\t\t * monitor
"""

PHY_NO_AP = """Wiphy phy{n}
\tSupported interface modes:
\t\t * IBSS
\t\t * managed
\t\t * AP/VLAN
\t\t * monitor
\tBand 1:
\t\tFrequencies:
\t\t\t* 2412 MHz [1] (20.0 dBm)
"""

PHY_5GHZ_ONLY = """Wiphy phy{n}
\tSupported interface modes:
\t\t * managed
\t\t * AP
\tBand 2:
\t\tFrequencies:
\t\t\t* 2412.0 MHz [1] (disabled)
\t\t\t* 5180.0 MHz [36] (20.0 dBm)
"""


class FakeSystem:
    """A /sys/class/net tree plus the matching command output."""

    def __init__(self, root: Path, runner: FakeRunner) -> None:
        self.root = root
        self.net = root / "sys/class/net"
        self.net.mkdir(parents=True)
        self.runner = runner
        self.nm_states: dict[str, str] = {}
        self.profiles: dict[str, str] = {}  # uuid -> interface (autoconnect yes)
        self._phys = 0
        self._sync_nmcli()

    def add(
        self,
        name: str,
        mac: str,
        *,
        usb: tuple[str, str] | None = None,
        driver: str = "brcmfmac",
        phy_info: str = PHY_AP,
        address: str | None = None,
        nm_state: str = "disconnected",
    ) -> None:
        n = self._phys
        self._phys += 1
        if usb:
            usb_dir = self.root / f"sys/devices/platform/usb1/1-1/1-1.{n}"
            device = usb_dir / f"1-1.{n}:1.0"
            device.mkdir(parents=True)
            (usb_dir / "idVendor").write_text("0e8d\n")
            (usb_dir / "idProduct").write_text("7612\n")
            (usb_dir / "manufacturer").write_text(usb[0] + "\n")
            (usb_dir / "product").write_text(usb[1] + "\n")
        else:
            device = self.root / f"sys/devices/platform/soc/mmc1/mmc1:0001:{n}"
            device.mkdir(parents=True)
        driver_dir = self.root / f"sys/bus/drivers/{driver}"
        driver_dir.mkdir(parents=True, exist_ok=True)
        (device / "driver").symlink_to(driver_dir)

        iface = self.net / name
        iface.mkdir()
        (iface / "address").write_text(mac + "\n")
        (iface / "wireless").mkdir()
        (iface / "phy80211").mkdir()
        (iface / "phy80211" / "name").write_text(f"phy{n}\n")
        (iface / "device").symlink_to(device)

        self.runner.replies[("iw", "phy", f"phy{n}", "info")] = phy_info.format(n=n)
        self.runner.replies[("ip", "-4", "-o", "addr", "show", "dev", name)] = (
            f"3: {name}    inet {address} brd 192.168.1.255 scope global {name}\n"
            if address
            else ""
        )
        self.nm_states[name] = nm_state
        self._sync_nmcli()

    def remove(self, name: str) -> None:
        for child in (self.net / name).iterdir():
            if child.is_dir() and not child.is_symlink():
                for f in child.iterdir():
                    f.unlink()
                child.rmdir()
            else:
                child.unlink()
        (self.net / name).rmdir()

    def _sync_nmcli(self) -> None:
        r = self.runner.replies
        r[("nmcli", "-t", "-f", "DEVICE,STATE", "device")] = "".join(
            f"{d}:{s}\n" for d, s in self.nm_states.items()
        )
        r[("nmcli", "-t", "-f", "UUID,TYPE", "connection", "show")] = "".join(
            f"{u}:802-11-wireless\n" for u in self.profiles
        )
        for uuid, iface in self.profiles.items():
            r[
                (
                    "nmcli",
                    "-g",
                    "connection.interface-name,connection.autoconnect",
                    "connection",
                    "show",
                    uuid,
                )
            ] = f"{iface}\nyes\n"


def _system(tmp_path: Path) -> tuple[FakeRunner, FakeSystem]:
    runner = FakeRunner()
    return runner, FakeSystem(tmp_path, runner)


def _pi_with_two_sticks(system: FakeSystem) -> None:
    """Built-in Wi-Fi used by Home Assistant, a good stick and a Realtek one."""
    system.add(
        "wlan0",
        "dc:a6:32:00:00:01",
        address="192.168.1.50/24",
        nm_state="connected",
    )
    system.add(
        "wlan1",
        "00:c0:ca:00:00:02",
        usb=("MediaTek Inc.", "Wireless"),
        driver="mt76x2u",
    )
    system.add(
        "wlan2",
        "00:e0:4c:00:00:03",
        usb=("Realtek", "802.11n NIC"),
        driver="rtl8xxxu",
        phy_info=PHY_NO_AP,
    )


def _adapters(tmp_path: Path) -> list:
    runner, system = _system(tmp_path)
    _pi_with_two_sticks(system)
    return bridge.discover_adapters(runner, system.net)


def test_supports_access_point() -> None:
    assert bridge.supports_access_point(PHY_AP.format(n=0))
    assert not bridge.supports_access_point(PHY_NO_AP.format(n=0))
    assert not bridge.supports_access_point(PHY_5GHZ_ONLY.format(n=0))
    assert not bridge.supports_access_point("")


def test_discover_adapters(tmp_path: Path) -> None:
    wlan0, wlan1, wlan2 = _adapters(tmp_path)

    assert (wlan0.name, wlan0.usb, wlan0.description) == ("wlan0", False, "Broadcom")
    assert wlan0.in_use == "is in use by Home Assistant (address 192.168.1.50/24)"
    assert not wlan0.usable

    assert wlan1.label == "wlan1: USB, MediaTek Inc. Wireless"
    assert wlan1.mac == "00:c0:ca:00:00:02"
    assert wlan1.usable

    assert wlan2.ap_capable is False
    assert "access-point" in wlan2.problem
    assert not wlan2.usable


def test_discover_skips_the_pairing_station_and_wired(tmp_path: Path) -> None:
    runner, system = _system(tmp_path)
    system.add("wlan0", "dc:a6:32:00:00:01")
    (system.net / "eth0").mkdir()
    (system.net / "eth0" / "address").write_text("dc:a6:32:00:00:09\n")
    (system.net / bridge.STATION_INTERFACE).mkdir()
    (system.net / bridge.STATION_INTERFACE / "wireless").mkdir()
    assert [a.name for a in bridge.discover_adapters(runner, system.net)] == ["wlan0"]


def test_wifi_set_up_in_home_assistant_is_left_alone(tmp_path: Path) -> None:
    runner, system = _system(tmp_path)
    system.profiles["uuid-1"] = "wlan0"
    system.add("wlan0", "dc:a6:32:00:00:01")  # out of range: disconnected
    adapters = bridge.discover_adapters(runner, system.net)
    (wlan0,) = adapters
    assert "Settings > System > Network" in wlan0.reserved
    assert wlan0.usable and not wlan0.free
    # Not picked automatically...
    sel = bridge.select_adapters(adapters, bridge.Options(), bridge.AdapterChoice())
    assert sel.ap is None and "Settings > System > Network" in sel.error
    # ...but allowed when chosen, as before this check existed.
    sel = bridge.select_adapters(
        adapters, bridge.Options(interface="wlan0"), bridge.AdapterChoice()
    )
    assert sel.ap.name == "wlan0"
    # Not reserved once the bridge runs on it.
    (wlan0,) = bridge.discover_adapters(runner, system.net, frozenset({"wlan0"}))
    assert wlan0.free


def test_select_prefers_a_free_usb_adapter(tmp_path: Path) -> None:
    adapters = _adapters(tmp_path)
    sel = bridge.select_adapters(adapters, bridge.Options(), bridge.AdapterChoice())
    assert sel.error is None
    assert sel.ap.name == "wlan1" and sel.ap_automatic
    assert sel.pair is None  # nothing else is free


def test_select_uses_a_second_free_adapter_for_pairing(tmp_path: Path) -> None:
    runner, system = _system(tmp_path)
    system.add("wlan0", "dc:a6:32:00:00:01")
    system.add("wlan1", "00:c0:ca:00:00:02", usb=("MediaTek", "MT7612U"), driver="mt76x2u")
    adapters = bridge.discover_adapters(runner, system.net)

    sel = bridge.select_adapters(adapters, bridge.Options(), bridge.AdapterChoice())
    assert (sel.ap.name, sel.pair.name) == ("wlan1", "wlan0")
    assert sel.pair_automatic

    # "none" in the app, or "same" in Home Assistant, pairs with one adapter.
    sel = bridge.select_adapters(
        adapters, bridge.Options(pairing_interface="none"), bridge.AdapterChoice()
    )
    assert sel.pair is None
    sel = bridge.select_adapters(
        adapters, bridge.Options(), bridge.AdapterChoice(pairing_interface="same")
    )
    assert sel.pair is None


def test_select_sticks_to_the_remembered_adapter(tmp_path: Path) -> None:
    runner, system = _system(tmp_path)
    system.add("wlan1", "00:c0:ca:00:00:02", usb=("MediaTek", "A"), driver="mt76x2u")
    system.add("wlan2", "00:c0:ca:00:00:03", usb=("MediaTek", "B"), driver="mt76x2u")
    adapters = bridge.discover_adapters(runner, system.net)
    choice = bridge.AdapterChoice(remembered={"interface": "00:c0:ca:00:00:03"})

    sel = bridge.select_adapters(adapters, bridge.Options(), choice)

    # Stick B, wherever it is in the list; without the memory, wlan1 would win.
    assert sel.ap.mac == "00:c0:ca:00:00:03"
    assert sel.pair.mac == "00:c0:ca:00:00:02"


def test_select_app_option(tmp_path: Path) -> None:
    adapters = _adapters(tmp_path)

    def select(interface: str):
        return bridge.select_adapters(
            adapters, bridge.Options(interface=interface), bridge.AdapterChoice()
        )

    sel = select("wlan1")
    assert sel.ap.name == "wlan1" and not sel.ap_automatic
    # By MAC address too.
    assert select("00:C0:CA:00:00:02").ap.name == "wlan1"

    sel = select("wlan0")
    assert sel.ap is None
    assert sel.error.startswith("wlan0 is in use by Home Assistant")

    sel = select("wlan9")
    assert "wlan9 was not found" in sel.error


def test_choice_in_home_assistant_wins_and_falls_back(tmp_path: Path) -> None:
    runner, system = _system(tmp_path)
    system.add("wlan0", "dc:a6:32:00:00:01")
    system.add("wlan1", "00:c0:ca:00:00:02", usb=("MediaTek", "A"), driver="mt76x2u")
    adapters = bridge.discover_adapters(runner, system.net)

    choice = bridge.AdapterChoice(interface="dc:a6:32:00:00:01", pairing_interface="same")
    sel = bridge.select_adapters(adapters, bridge.Options(interface="wlan1"), choice)
    assert sel.ap.name == "wlan0" and sel.pair is None

    # The chosen stick is unplugged: back to the app's setting, with a note.
    choice = bridge.AdapterChoice(interface="00:11:22:33:44:55")
    sel = bridge.select_adapters(adapters, bridge.Options(), choice)
    assert sel.ap.name == "wlan1"
    assert "00:11:22:33:44:55" in sel.notes[0] and "is not connected" in sel.notes[0]


def test_no_usable_adapter(tmp_path: Path) -> None:
    runner, system = _system(tmp_path)
    system.add("wlan0", "dc:a6:32:00:00:01", address="192.168.1.50/24", nm_state="connected")
    adapters = bridge.discover_adapters(runner, system.net)
    sel = bridge.select_adapters(adapters, bridge.Options(), bridge.AdapterChoice())
    assert sel.ap is None
    assert "wlan0 is in use by Home Assistant" in sel.error
    assert "Plug in a USB Wi-Fi adapter" in sel.error

    assert "No Wi-Fi adapter was found" in bridge.no_adapter_message([])


def _bridge(tmp_path: Path, runner: FakeRunner, system: FakeSystem, **opts) -> bridge.Bridge:
    data = tmp_path / "data"
    data.mkdir(exist_ok=True)
    run = tmp_path / "run"
    run.mkdir(exist_ok=True)
    return bridge.Bridge(
        bridge.Options(**opts), "s3cret-pass", runner, run, data_dir=data, sys_net=system.net
    )


def test_bridge_switches_adapters(tmp_path: Path) -> None:
    runner, system = _system(tmp_path)
    system.add("wlan0", "dc:a6:32:00:00:01")
    system.add("wlan1", "00:c0:ca:00:00:02", usb=("MediaTek", "A"), driver="mt76x2u")
    b = _bridge(tmp_path, runner, system)

    b.refresh()
    assert b.access_point.running
    assert (b.ap_radio.interface, b.pair_radio.interface) == ("wlan1", "wlan0")
    assert ("nmcli", "device", "set", "wlan1", "managed", "no") in runner.commands
    assert ("ip", "addr", "add", "10.240.0.1/24", "dev", "wlan1") in runner.commands
    saved = json.loads((tmp_path / "data/adapters.json").read_text())
    assert saved["remembered"] == {
        "interface": "00:c0:ca:00:00:02",
        "pairing_interface": "dc:a6:32:00:00:01",
    }

    # Choose the built-in adapter in Home Assistant, pairing on the same one.
    runner.commands.clear()
    info = b.choose_adapters({"interface": "dc:a6:32:00:00:01", "pairing_interface": "same"})
    assert info["active"] == {"interface": "wlan0", "pairing_interface": None}
    assert info["running"] is True
    assert ("nmcli", "device", "set", "wlan1", "managed", "yes") in runner.commands
    assert ("ip", "addr", "add", "10.240.0.1/24", "dev", "wlan0") in runner.commands
    assert b.pairer.shares_radio

    # The choice survives a restart of the app.
    b2 = _bridge(tmp_path, runner, system)
    b2.refresh()
    assert b2.ap_radio.interface == "wlan0"


def test_bridge_rejects_unusable_choices(tmp_path: Path) -> None:
    runner, system = _system(tmp_path)
    _pi_with_two_sticks(system)
    b = _bridge(tmp_path, runner, system)
    b.refresh()
    for value, message in (
        ("dc:a6:32:00:00:01", "wlan0 is in use"),
        ("wlan2", "access-point"),
        ("aa:bb:cc:dd:ee:ff", "was not found"),
    ):
        try:
            b.choose_adapters({"interface": value})
        except bridge.BridgeError as err:
            assert message in str(err)
        else:
            raise AssertionError(f"{value} was accepted")
    assert b.ap_radio.interface == "wlan1"


def test_bridge_waits_for_an_adapter_and_follows_unplugging(tmp_path: Path) -> None:
    runner, system = _system(tmp_path)
    system.add("wlan0", "dc:a6:32:00:00:01", address="192.168.1.50/24", nm_state="connected")
    b = _bridge(tmp_path, runner, system)

    b.refresh()
    assert not b.access_point.running
    assert "wlan0 is in use" in b.status()["network"]["error"]
    try:
        b.pairer.start("AriaBridge", "pw", 10)
    except bridge.BridgeError as err:
        assert "no Wi-Fi adapter" in str(err)
    else:
        raise AssertionError("pairing started without an adapter")

    # A stick is plugged in: picked up on the next check.
    system.add("wlan1", "00:c0:ca:00:00:02", usb=("MediaTek", "A"), driver="mt76x2u")
    b.check()
    assert b.access_point.running and b.ap_radio.interface == "wlan1"
    assert b.status()["network"]["error"] is None

    # ...and unplugged again.
    system.remove("wlan1")
    b.check()
    assert b.ap_radio is None
    assert not b.access_point.running


def test_adapters_api(tmp_path: Path, socket_enabled) -> None:
    runner, system = _system(tmp_path)
    _pi_with_two_sticks(system)
    b = _bridge(tmp_path, runner, system)
    b.refresh()
    api = _start(bridge._FreebindServer(("127.0.0.1", 0), bridge.make_api_handler(b)))
    try:
        conn = http.client.HTTPConnection("127.0.0.1", api.server_port)
        conn.request("GET", "/adapters")
        info = json.loads(conn.getresponse().read())
        assert [a["name"] for a in info["adapters"]] == ["wlan0", "wlan1", "wlan2"]
        assert [a["usable"] for a in info["adapters"]] == [False, True, False]
        assert info["app_setting"] == {"interface": "auto", "pairing_interface": "auto"}
        assert info["choice"] == {"interface": "app", "pairing_interface": "app"}
        assert info["active"] == {"interface": "wlan1", "pairing_interface": None}
        assert info["automatic"]["interface"] is True

        conn.request("POST", "/adapters", body=json.dumps({"interface": "wlan2"}))
        resp = conn.getresponse()
        assert resp.status == 409
        assert "access-point" in json.loads(resp.read())["error"]

        conn.request(
            "POST", "/adapters", body=json.dumps({"interface": "wlan1", "pairing_interface": "app"})
        )
        resp = conn.getresponse()
        assert resp.status == 200
        assert json.loads(resp.read())["choice"]["interface"] == "00:c0:ca:00:00:02"
    finally:
        api.shutdown()

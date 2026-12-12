"""Tests for the Aria Reborn Wi-Fi Bridge add-on's logic, with the radio faked."""

from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
from pathlib import Path
import sys
import threading
import urllib.error

import pytest

_spec = importlib.util.spec_from_file_location(
    "aria_bridge_app", Path(__file__).parents[2] / "aria_bridge" / "app" / "bridge.py"
)
bridge = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = bridge
_spec.loader.exec_module(bridge)


class FakeProc:
    def __init__(self) -> None:
        self.alive = True

    def poll(self):
        return None if self.alive else 0

    def terminate(self) -> None:
        self.alive = False

    def wait(self, timeout=None) -> int:
        return 0

    def kill(self) -> None:
        self.alive = False


class FakeRunner:
    """Pretends to be the system: records commands, simulates iw."""

    def __init__(
        self,
        ssids_seen: list[list[tuple[str, int]]] | None = None,
        virtual_interfaces: bool = True,
    ) -> None:
        self.commands: list[tuple[str, ...]] = []
        self.started: list[tuple[str, ...]] = []
        self.scans = list(ssids_seen or [])
        self.connected: str | None = None
        self.virtual_interfaces = virtual_interfaces
        # Canned output for exact commands (iw phy, ip addr, nmcli).
        self.replies: dict[tuple[str, ...], str] = {}

    def run(self, *cmd: str, check: bool = True, timeout: float = 30) -> str:
        self.commands.append(cmd)
        if cmd in self.replies:
            return self.replies[cmd]
        if cmd[:2] == ("iw", "dev") and cmd[3] == "interface" and not self.virtual_interfaces:
            if check:
                raise bridge.BridgeError("command failed: Operation not supported (-95)")
            return ""
        if cmd[:2] == ("iw", "dev") and cmd[3] == "scan":
            seen = self.scans.pop(0) if self.scans else []
            return "".join(
                f"BSS 00:11:22:33:44:{i:02x}(on {cmd[2]})\n\tfreq: {2407 + 5 * ch}\n"
                f"\tSSID: {ssid}\n\tDS Parameter set: channel {ch}\n"
                for i, (ssid, ch) in enumerate(seen)
            )
        if cmd[:2] == ("iw", "dev") and cmd[3] == "connect":
            self.connected = cmd[4]
        if cmd[:2] == ("iw", "dev") and cmd[3] == "link":
            if self.connected:
                return f"Connected to 00:11:22:33:44:55 (on {cmd[2]})\n\tSSID: {self.connected}\n"
            return "Not connected.\n"
        if cmd[:2] == ("iw", "dev") and cmd[3] == "disconnect":
            self.connected = None
        return ""

    def start(self, *cmd: str) -> FakeProc:
        self.started.append(cmd)
        return FakeProc()


# The scale's reply from a real pairing attempt.
NOT_FOUND_REPLY = (
    "{\n"
    '     "networks": [ \n'
    "    ], \n"
    '     "error_code" : 2,\n'
    """     "error_msg" :  'Selected network not found. Please try again.' \n"""
    "}"
)
ACCEPTED_REPLY = '{"error_code": 0}'


class FakeScale:
    """Replies like the scale: 'not found' a few times, then accepts."""

    def __init__(self, not_found: int = 0, reply: str = ACCEPTED_REPLY) -> None:
        self.not_found = not_found
        self.reply = reply
        self.sent: list[tuple[str, str]] = []

    def __call__(self, ssid: str, password: str) -> str:
        self.sent.append((ssid, password))
        if len(self.sent) <= self.not_found:
            return NOT_FOUND_REPLY
        return self.reply


def page() -> str:
    return '<form action="/scale/setup"><input name="ssid"></form><a href="?custom_password=x">'


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch) -> None:
    monkeypatch.setattr(bridge.time, "sleep", lambda _s: None)


def make_bridge(tmp_path: Path, runner: FakeRunner, **opts) -> bridge.Bridge:
    """A bridge on fixed interfaces (wlan0 unless given), without discovery."""
    opts.setdefault("interface", "wlan0")
    options = bridge.Options(**opts)
    b = bridge.Bridge(options, "s3cret-pass", runner, tmp_path)
    b.use(options.interface, options.pairing_interface or None)
    return b


def test_options_validation() -> None:
    bridge.Options().validate()
    with pytest.raises(bridge.BridgeError, match="password"):
        bridge.Options(password="short").validate()
    with pytest.raises(bridge.BridgeError, match="country"):
        bridge.Options(country="usa").validate()
    with pytest.raises(bridge.BridgeError, match="channel"):
        bridge.Options(channel=36).validate()


def test_generated_password_is_kept(tmp_path: Path) -> None:
    first = bridge.load_or_create_password(bridge.Options(), tmp_path)
    assert len(first) == 20
    assert bridge.load_or_create_password(bridge.Options(), tmp_path) == first
    assert bridge.load_or_create_password(bridge.Options(password="mine-12345"), tmp_path) == (
        "mine-12345"
    )


def test_config_files() -> None:
    conf = bridge.hostapd_config(bridge.Options(country="GB", channel=11), "pw-123456", "wlan0")
    assert "ssid=AriaBridge\n" in conf
    assert "country_code=GB\n" in conf
    assert "channel=11\n" in conf
    assert "wpa=2\n" in conf
    assert "TKIP" not in conf
    compat = bridge.hostapd_config(bridge.Options(wpa_compatibility=True), "pw-123456", "wlan0")
    assert "wpa=3\n" in compat and "wpa_pairwise=TKIP CCMP\n" in compat

    dns = bridge.dnsmasq_config("wlan0", Path("/tmp/leases"))
    assert "address=/#/10.240.0.1" in dns
    assert "no-resolv" in dns
    assert "dhcp-range=10.240.0.10,10.240.0.60" in dns


def test_access_point_start_stop(tmp_path: Path) -> None:
    runner = FakeRunner()
    b = make_bridge(tmp_path, runner)
    b.access_point.start()
    assert b.access_point.running
    assert [c[0] for c in runner.started] == ["hostapd", "dnsmasq"]
    assert ("ip", "addr", "add", "10.240.0.1/24", "dev", "wlan0") in runner.commands
    b.access_point.stop()
    assert not b.access_point.running


def test_parse_setup_reply() -> None:
    reply = bridge.parse_setup_reply(NOT_FOUND_REPLY)
    assert not reply.accepted
    assert reply.error_code == 2
    assert reply.message == "Selected network not found. Please try again."
    assert reply.networks == []

    seen = bridge.parse_setup_reply(
        '{"networks": [{"ssid": "Home"}, {"ssid": "AriaBridge"}], "error_code": 2}'
    )
    assert seen.networks == ["Home", "AriaBridge"]
    assert bridge.parse_setup_reply(ACCEPTED_REPLY).accepted
    assert bridge.parse_setup_reply("").accepted


def test_parse_scan() -> None:
    output = (
        "BSS 11:22:33:44:55:66(on wlan0)\n\tfreq: 2462.0\n\tSSID: Aria A5A729\n"
        "BSS 11:22:33:44:55:77(on wlan0)\n\tfreq: 2437\n\tSSID: Home\n"
        "\tDS Parameter set: channel 6\n"
        "BSS 11:22:33:44:55:88(on wlan0)\n\tfreq: 5180\n\tSSID: Home-5G\n"
    )
    assert bridge.parse_scan(output) == [("Aria A5A729", 11), ("Home", 6), ("Home-5G", None)]


def _pairer(b: bridge.Bridge, scale: FakeScale) -> bridge.Pairer:
    b.pairer._send = scale
    b.pairer._fetch_page = page
    return b.pairer


def test_one_adapter_keeps_network_visible(tmp_path: Path) -> None:
    runner = FakeRunner(ssids_seen=[[("Home", 1)], [("Home", 1), ("Aria A5A729", 11)]])
    b = make_bridge(tmp_path, runner)
    b.access_point.start()
    scale = FakeScale(not_found=2)
    pairer = _pairer(b, scale)

    pairer.run("AriaBridge", "s3cret-pass", timeout=30)

    assert pairer.status.state == "done", pairer.status.message
    assert pairer.status.scale == "Aria A5A729"
    # A virtual interface joined the scale; it was removed afterwards.
    assert ("iw", "dev", "wlan0", "interface", "add", "ariasta0", "type", "managed") in [
        c[:8] for c in runner.commands
    ]
    assert ("iw", "dev", "ariasta0", "connect", "Aria A5A729") in runner.commands
    assert ("ip", "addr", "add", "192.168.240.177/24", "dev", "ariasta0") in runner.commands
    assert ("iw", "dev", "ariasta0", "del") in runner.commands
    # The bridge network moved to the scale's channel instead of going off.
    assert [c[0] for c in runner.started] == ["hostapd", "dnsmasq", "hostapd", "dnsmasq"]
    assert b.access_point.channel == 11
    assert "channel=11" in (tmp_path / "hostapd.conf").read_text()
    assert b.access_point.running
    # It retried while the scale was still scanning.
    assert scale.sent == [("AriaBridge", "s3cret-pass")] * 3
    assert not pairer.busy


def test_one_adapter_same_channel_no_restart(tmp_path: Path) -> None:
    runner = FakeRunner(ssids_seen=[[("Aria A5A729", 6)]])
    b = make_bridge(tmp_path, runner)
    b.access_point.start()
    pairer = _pairer(b, FakeScale())
    pairer.run("AriaBridge", "pw", timeout=30)
    assert pairer.status.state == "done"
    assert len(runner.started) == 2


def test_one_adapter_without_virtual_interfaces(tmp_path: Path) -> None:
    runner = FakeRunner(ssids_seen=[[("Aria A5A729", 11)]], virtual_interfaces=False)
    b = make_bridge(tmp_path, runner)
    b.access_point.start()
    scale = FakeScale(not_found=99)
    pairer = _pairer(b, scale)

    pairer.run("AriaBridge", "pw", timeout=30)

    assert pairer.status.state == "error"
    assert "couldn't find the network 'AriaBridge'" in pairer.status.message
    assert "second Wi-Fi adapter" in pairer.status.message
    assert ("iw", "dev", "wlan0", "connect", "Aria A5A729") in runner.commands
    # The network was off while pairing and is back now.
    assert [c[0] for c in runner.started] == ["hostapd", "dnsmasq", "hostapd", "dnsmasq"]
    assert b.access_point.running
    assert not pairer.busy


def test_refusal_is_an_error(tmp_path: Path) -> None:
    runner = FakeRunner(ssids_seen=[[("Aria A5A729", 6)]])
    b = make_bridge(tmp_path, runner)
    b.access_point.start()
    pairer = _pairer(b, FakeScale(reply='{"error_code": 5, "error_msg": "Invalid password"}'))
    pairer.run("Home", "wrong", timeout=30)
    assert pairer.status.state == "error"
    assert "refused the settings: Invalid password (error 5)" in pairer.status.message


def test_pairing_with_second_adapter_keeps_network_up(tmp_path: Path) -> None:
    runner = FakeRunner(ssids_seen=[[("Aria ABCDEF", 11)]])
    b = make_bridge(tmp_path, runner, pairing_interface="wlan1")
    b.access_point.start()
    pairer = _pairer(b, FakeScale())

    pairer.run("AriaBridge", "s3cret-pass", timeout=30)

    assert pairer.status.state == "done"
    assert ("iw", "dev", "wlan1", "connect", "Aria ABCDEF") in runner.commands
    assert not any(c[3:5] == ("interface", "add") for c in runner.commands if len(c) > 4)
    assert len(runner.started) == 2  # never restarted
    assert b.access_point.running


def test_pairing_times_out_without_a_scale(tmp_path: Path) -> None:
    runner = FakeRunner(ssids_seen=[[("Home", 1)]] * 5)
    b = make_bridge(tmp_path, runner)
    b.access_point.start()
    b.pairer.run("AriaBridge", "pw", timeout=0.01)
    assert b.pairer.status.state == "error"
    assert "SETUP ACTIVE" in b.pairer.status.message
    assert b.access_point.running
    assert ("iw", "dev", "ariasta0", "del") in runner.commands


def test_pairing_reports_unreachable_scale(tmp_path: Path) -> None:
    runner = FakeRunner(ssids_seen=[[("Aria 0A1B2C", 6)]])
    b = make_bridge(tmp_path, runner)
    b.access_point.start()

    def fail(ssid, pw):
        raise urllib.error.URLError("timed out")

    b.pairer._send = fail
    b.pairer._fetch_page = page
    b.pairer.run("AriaBridge", "pw", timeout=30)
    assert b.pairer.status.state == "error"
    assert "did not answer" in b.pairer.status.message
    assert b.access_point.running


class _Upstream(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        reply = b"RESP:" + body
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "1")
        self.end_headers()
        self.wfile.write(b"T")

    def log_message(self, *args) -> None:
        pass


def _start(server):
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_proxy_forwards_scale_requests(socket_enabled) -> None:
    upstream = _start(ThreadingHTTPServer(("127.0.0.1", 0), _Upstream))
    proxy = _start(
        bridge._FreebindServer(
            ("127.0.0.1", 0),
            bridge.make_proxy_handler(f"http://127.0.0.1:{upstream.server_port}"),
        )
    )
    try:
        conn = http.client.HTTPConnection("127.0.0.1", proxy.server_port)
        payload = bytes(range(256)) * 2
        conn.request("POST", "/scale/upload", body=payload, headers={"Host": "www.fitbit.com"})
        resp = conn.getresponse()
        assert resp.status == 200
        assert resp.getheader("Content-Length") == str(len(payload) + 5)
        assert resp.read() == b"RESP:" + payload

        conn.request("GET", "/scale/validate")
        assert conn.getresponse().read() == b"T"

        conn.request("GET", "/somewhere-else")
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 404
    finally:
        proxy.shutdown()
        upstream.shutdown()


def test_api(tmp_path: Path, socket_enabled) -> None:
    runner = FakeRunner(ssids_seen=[[("Aria 0A1B2C", 6)]])
    b = make_bridge(tmp_path, runner)
    b.access_point.start()
    scale = FakeScale()
    _pairer(b, scale)
    sent = scale.sent
    api = _start(bridge._FreebindServer(("127.0.0.1", 0), bridge.make_api_handler(b)))
    try:
        conn = http.client.HTTPConnection("127.0.0.1", api.server_port)
        conn.request("GET", "/status")
        status = json.loads(conn.getresponse().read())
        assert status["network"]["ssid"] == "AriaBridge"
        assert status["network"]["running"] is True
        assert status["pairing"]["state"] == "idle"

        conn.request("POST", "/pair", body=json.dumps({"ssid": "Home", "password": "hunter22"}))
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 202
        b.pairer._thread.join(5)
        assert b.pairer.status.state == "done"
        assert sent == [("Home", "hunter22")]

        # Without an ssid, the scale is paired to the bridge network.
        runner.scans = [[("Aria 0A1B2C", 6)]]
        conn.request("POST", "/pair", body=b"{}")
        conn.getresponse().read()
        b.pairer._thread.join(5)
        assert sent[-1] == ("AriaBridge", "s3cret-pass")
    finally:
        api.shutdown()

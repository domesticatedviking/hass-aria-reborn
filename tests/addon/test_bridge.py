"""Tests for the Aria Bridge add-on's logic, with the radio faked."""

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

    def __init__(self, ssids_seen: list[list[str]] | None = None) -> None:
        self.commands: list[tuple[str, ...]] = []
        self.started: list[tuple[str, ...]] = []
        self.scans = list(ssids_seen or [])
        self.connected: str | None = None

    def run(self, *cmd: str, check: bool = True, timeout: float = 30) -> str:
        self.commands.append(cmd)
        if cmd[:2] == ("iw", "dev") and cmd[3] == "scan":
            seen = self.scans.pop(0) if self.scans else []
            return "".join(f"BSS 00:11:22:33:44:55\n\tSSID: {s}\n" for s in seen)
        if cmd[:2] == ("iw", "dev") and cmd[3] == "connect":
            self.connected = cmd[4]
        if cmd[:2] == ("iw", "dev") and cmd[3] == "link":
            if self.connected:
                return f"Connected to 00:11:22:33:44:55 (on wlan0)\n\tSSID: {self.connected}\n"
            return "Not connected.\n"
        if cmd[:2] == ("iw", "dev") and cmd[3] == "disconnect":
            self.connected = None
        return ""

    def start(self, *cmd: str) -> FakeProc:
        self.started.append(cmd)
        return FakeProc()


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch) -> None:
    monkeypatch.setattr(bridge.time, "sleep", lambda _s: None)


def make_bridge(tmp_path: Path, runner: FakeRunner, **opts) -> bridge.Bridge:
    options = bridge.Options(**opts)
    return bridge.Bridge(options, "s3cret-pass", runner, tmp_path)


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


def test_pairing_with_one_adapter(tmp_path: Path) -> None:
    runner = FakeRunner(ssids_seen=[["Home"], ["Home", "Aria 0A1B2C"]])
    b = make_bridge(tmp_path, runner)
    b.access_point.start()
    sent = []
    b.pairer._send = lambda ssid, pw: sent.append((ssid, pw)) or ""

    b.pairer.run("AriaBridge", "s3cret-pass", timeout=30)

    assert b.pairer.status.state == "done", b.pairer.status.message
    assert b.pairer.status.scale == "Aria 0A1B2C"
    assert sent == [("AriaBridge", "s3cret-pass")]
    assert ("iw", "dev", "wlan0", "connect", "Aria 0A1B2C") in runner.commands
    assert ("ip", "addr", "add", "192.168.240.177/24", "dev", "wlan0") in runner.commands
    # The bridge network was taken down for pairing and is back up.
    assert [c[0] for c in runner.started] == ["hostapd", "dnsmasq", "hostapd", "dnsmasq"]
    assert b.access_point.running
    assert not b.pairer.busy


def test_pairing_with_second_adapter_keeps_network_up(tmp_path: Path) -> None:
    runner = FakeRunner(ssids_seen=[["Aria ABCDEF"]])
    b = make_bridge(tmp_path, runner, pairing_interface="wlan1")
    b.access_point.start()
    b.pairer._send = lambda ssid, pw: ""

    b.pairer.run("AriaBridge", "s3cret-pass", timeout=30)

    assert b.pairer.status.state == "done"
    assert ("iw", "dev", "wlan1", "connect", "Aria ABCDEF") in runner.commands
    assert len(runner.started) == 2  # never restarted
    assert b.access_point.running


def test_pairing_times_out_without_a_scale(tmp_path: Path) -> None:
    runner = FakeRunner(ssids_seen=[["Home"]] * 5)
    b = make_bridge(tmp_path, runner)
    b.access_point.start()
    b.pairer.run("AriaBridge", "pw", timeout=0.01)
    assert b.pairer.status.state == "error"
    assert "SETUP ACTIVE" in b.pairer.status.message
    assert b.access_point.running


def test_pairing_reports_unreachable_scale(tmp_path: Path) -> None:
    runner = FakeRunner(ssids_seen=[["Aria 0A1B2C"]])
    b = make_bridge(tmp_path, runner)
    b.access_point.start()

    def fail(ssid, pw):
        raise urllib.error.URLError("timed out")

    b.pairer._send = fail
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
    runner = FakeRunner(ssids_seen=[["Aria 0A1B2C"]])
    b = make_bridge(tmp_path, runner)
    b.access_point.start()
    sent = []
    b.pairer._send = lambda ssid, pw: sent.append((ssid, pw)) or "OK"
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
        runner.scans = [["Aria 0A1B2C"]]
        conn.request("POST", "/pair", body=b"{}")
        conn.getresponse().read()
        b.pairer._thread.join(5)
        assert sent[-1] == ("AriaBridge", "s3cret-pass")
    finally:
        api.shutdown()

"""The Wi-Fi Bridge's relay key, allowed scales and firewall."""

from __future__ import annotations

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from typing import ClassVar

import pytest

from .test_bridge import FakeRunner, FakeScale, _start, bridge, make_bridge, no_sleep, page

__all__ = ["no_sleep"]

SCALE = "20:f8:5e:0a:1b:2c"
OTHER = "de:ad:be:ef:00:01"
RELAY = "/api/aria_reborn/relay/" + "ab12" * 12


def arp_table(path: Path, ip: str, mac: str, interface: str = "wlan0") -> None:
    path.write_text(
        "IP address       HW type     Flags       HW address            Mask     Device\n"
        f"{ip:<16} 0x1         0x2         {mac}     *        {interface}\n"
        "192.168.1.26     0x1         0x2         11:22:33:44:55:66     *        eth0\n"
    )


# -- allowed scales ---------------------------------------------------------------


def test_learns_the_first_scale_after_upgrade(tmp_path: Path) -> None:
    gate = bridge.ScaleGate(tmp_path)
    assert gate.learning and gate.is_allowed(None) and gate.acl() is None
    assert gate.learn(SCALE)
    assert not gate.learning
    assert gate.is_allowed(SCALE)
    assert not gate.is_allowed(OTHER)
    assert not gate.is_allowed(None)
    assert not gate.learn(OTHER)
    assert gate.acl() == [SCALE]
    # Kept across restarts.
    again = bridge.ScaleGate(tmp_path)
    assert again.acl() == [SCALE]


def test_pairing_opens_a_window_for_one_new_scale(tmp_path: Path) -> None:
    now = [1000.0]
    gate = bridge.ScaleGate(tmp_path, clock=lambda: now[0])
    gate.learn(SCALE)
    gate.open_learning(3600)
    assert gate.is_allowed(OTHER) and gate.acl() is None
    assert gate.learn(OTHER)
    assert gate.acl() == sorted([SCALE, OTHER])
    assert not gate.is_allowed("02:00:00:00:00:03")

    # The window closes by itself.
    gate.open_learning(3600)
    now[0] += 3601
    assert not gate.learning
    assert not gate.learn("02:00:00:00:00:03")


def test_forget_scales(tmp_path: Path) -> None:
    gate = bridge.ScaleGate(tmp_path)
    gate.learn(SCALE)
    gate.open_learning()
    gate.learn(OTHER)
    gate.keep_only([SCALE.upper().replace(":", "-")])
    assert gate.acl() == [SCALE]
    gate.keep_only([])
    assert gate.learning  # none left: the next scale is learned


def test_client_mac_from_the_kernel_then_leases(tmp_path: Path) -> None:
    arp = tmp_path / "arp"
    gate = bridge.ScaleGate(tmp_path, arp_file=arp)
    gate.interface = "wlan0"
    arp_table(arp, "10.240.0.23", SCALE.upper())
    assert gate.client_mac("10.240.0.23") == SCALE
    # The same IP on another interface doesn't count.
    assert gate.client_mac("192.168.1.26") is None
    gate.lease_file = tmp_path / "leases"
    gate.lease_file.write_text(f"1700000000 {OTHER} 10.240.0.24 aria *\n")
    assert gate.client_mac("10.240.0.24") == OTHER
    assert gate.client_mac("10.240.0.99") is None


@pytest.mark.parametrize(
    "path",
    [
        "",
        "relative",
        "/api/../etc",
        "/api/aria reborn",
        "/api/x?y=1",
        "http://evil.example/x",
        "/" + "a" * 300,
        None,
        42,
    ],
)
def test_relay_path_is_validated(tmp_path: Path, path) -> None:
    gate = bridge.ScaleGate(tmp_path)
    with pytest.raises(bridge.BridgeError):
        gate.set_relay_path(path)
    assert gate.relay_path is None


def test_relay_path_is_kept(tmp_path: Path) -> None:
    gate = bridge.ScaleGate(tmp_path)
    assert gate.set_relay_path(RELAY)
    assert not gate.set_relay_path(RELAY)
    assert bridge.ScaleGate(tmp_path).relay_path == RELAY
    # The status never shows the key.
    assert RELAY not in json.dumps(gate.info())


# -- the relay ------------------------------------------------------------------


class Upstream(BaseHTTPRequestHandler):
    """Home Assistant: answers only on the paths in ``serves``."""

    serves: ClassVar[tuple[str, ...]] = ()
    seen: ClassVar[list[tuple[str, str, dict[str, str]]]] = []

    def _answer(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        Upstream.seen.append((self.command, self.path, dict(self.headers)))
        ok = self.path.split("?")[0] in self.serves
        data = b"OK" if ok else b"404: Not Found"
        self.send_response(200 if ok else 404)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = _answer

    def log_message(self, *args) -> None:
        pass


def _serve(server):
    threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True
    ).start()
    return server


@pytest.fixture
def relay(tmp_path: Path, socket_enabled, monkeypatch):
    """A relay in front of a fake Home Assistant. The test client is the scale."""
    # The test connects from 127.0.0.1; make that the scale's network.
    monkeypatch.setattr(bridge, "AP_NETWORK", bridge.ipaddress.ip_network("127.0.0.0/8"))
    Upstream.seen = []
    Upstream.serves = (
        RELAY + "/scale/upload",
        RELAY + "/scale/register",
        RELAY + "/scale/validate",
    )
    upstream = _serve(ThreadingHTTPServer(("127.0.0.1", 0), Upstream))
    arp = tmp_path / "arp"
    arp_table(arp, "127.0.0.1", SCALE, interface="lo")
    gate = bridge.ScaleGate(tmp_path, arp_file=arp)
    gate.interface = "lo"
    gate.set_relay_path(RELAY)
    proxy = _serve(
        bridge._FreebindServer(
            ("127.0.0.1", 0),
            bridge.make_proxy_handler(f"http://127.0.0.1:{upstream.server_port}", gate),
        )
    )

    def request(method: str, path: str, body: bytes | None = None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", proxy.server_port, timeout=5)
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, data

    yield gate, arp, request
    proxy.shutdown()
    upstream.shutdown()


def test_relay_uses_the_key_and_strips_headers(relay) -> None:
    gate, _arp, request = relay
    status, data = request(
        "POST",
        "/scale/upload",
        b"weigh-in",
        {
            "Host": "www.fitbit.com",
            "X-Forwarded-For": "1.2.3.4",
            "Cookie": "token=abc",
            "Authorization": "Bearer stolen",
        },
    )
    assert (status, data) == (200, b"OK")
    method, path, headers = Upstream.seen[-1]
    assert (method, path) == ("POST", RELAY + "/scale/upload")
    lowered = {k.lower() for k in headers}
    assert not lowered & {"x-forwarded-for", "cookie", "authorization"}
    # The weigh-in taught the bridge which scale this is.
    assert gate.acl() == [SCALE]

    status, _ = request("GET", "/scale/register?serialNumber=20F85E0A1B2C&ssid=AriaBridge")
    assert status == 200
    assert (
        Upstream.seen[-1][1] == RELAY + "/scale/register?serialNumber=20F85E0A1B2C&ssid=AriaBridge"
    )


def test_relay_turns_away_other_devices(relay) -> None:
    gate, arp, request = relay
    request("POST", "/scale/upload", b"weigh-in")
    assert gate.acl() == [SCALE]
    # Another device with the Wi-Fi password: 404, nothing reaches Home Assistant.
    arp_table(arp, "127.0.0.1", OTHER, interface="lo")
    count = len(Upstream.seen)
    assert request("POST", "/scale/upload", b"weigh-in")[0] == 404
    assert request("GET", "/scale/validate")[0] == 404
    assert len(Upstream.seen) == count
    # A new scale is let in after pairing.
    gate.open_learning()
    assert request("POST", "/scale/upload", b"weigh-in")[0] == 200
    assert gate.acl() == sorted([SCALE, OTHER])


def test_failed_upload_teaches_nothing(relay) -> None:
    gate, _arp, request = relay
    Upstream.serves = ()
    assert request("POST", "/scale/upload", b"junk")[0] == 404
    assert gate.learning and gate.acl() is None
    # Register and validate never teach a MAC; only a valid weigh-in does.
    Upstream.serves = (RELAY + "/scale/validate", RELAY + "/scale/register")
    request("GET", "/scale/validate")
    request("GET", "/scale/register?serialNumber=1")
    assert gate.learning


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/"),
        ("GET", "/api/states"),
        ("GET", "/scale/setup"),
        ("POST", "/scale/upload/../../api/states"),
        ("POST", "/scale/upload%2F..%2F..%2Fapi"),
        ("GET", "/scale/validate?x=<script>"),
        ("PUT", "/scale/upload"),
        ("DELETE", "/scale/upload"),
        ("HEAD", "/scale/validate"),
    ],
)
def test_relay_only_passes_the_scales_requests(relay, method: str, path: str) -> None:
    _gate, _arp, request = relay
    count = len(Upstream.seen)
    assert request(method, path)[0] == 404
    assert len(Upstream.seen) == count


def test_relay_refuses_clients_off_the_scales_network(relay, monkeypatch) -> None:
    """A LAN machine with a route to 10.240.0.1 (the host answers on any interface)."""
    _gate, _arp, request = relay
    monkeypatch.setattr(bridge, "AP_NETWORK", bridge.ipaddress.ip_network("10.240.0.0/24"))
    count = len(Upstream.seen)
    assert request("POST", "/scale/upload", b"weigh-in")[0] == 404
    assert len(Upstream.seen) == count


def test_relay_falls_back_for_an_older_integration(relay) -> None:
    """Integration 0.3.x only serves /scale/*: weigh-ins keep working."""
    _gate, _arp, request = relay
    Upstream.serves = ("/scale/upload",)
    assert request("POST", "/scale/upload", b"weigh-in") == (200, b"OK")
    assert [p for _m, p, _h in Upstream.seen] == [RELAY + "/scale/upload", "/scale/upload"]


def test_relay_without_a_key_yet(relay) -> None:
    gate, _arp, request = relay
    gate.relay_path = None
    Upstream.serves = ("/scale/upload",)
    assert request("POST", "/scale/upload", b"weigh-in")[0] == 200
    assert Upstream.seen[-1][1] == "/scale/upload"


def test_relay_refuses_huge_bodies(relay) -> None:
    _gate, _arp, request = relay
    assert request("POST", "/scale/upload", b"x" * 70000)[0] == 404


# -- hostapd and the bridge ---------------------------------------------------------


def test_hostapd_mac_filter() -> None:
    options = bridge.Options()
    open_conf = bridge.hostapd_config(options, "pw12345678", "wlan1")
    assert "macaddr_acl" not in open_conf
    conf = bridge.hostapd_config(options, "pw12345678", "wlan1", accept_file=Path("/x/accept"))
    assert "macaddr_acl=1\n" in conf
    assert "accept_mac_file=/x/accept\n" in conf


def test_bridge_filters_wifi_once_the_scale_is_known(tmp_path: Path, monkeypatch) -> None:
    runner = FakeRunner()
    b = make_bridge(tmp_path, runner)
    b.access_point.start()
    conf = (tmp_path / "hostapd.conf").read_text()
    assert "macaddr_acl" not in conf  # learning: the scale can join after an upgrade
    assert ("nft", "-f", str(tmp_path / "firewall.nft")) in runner.commands
    assert 'iifname "wlan0" jump from_scale_network' in (tmp_path / "firewall.nft").read_text()

    b.gate.learn(SCALE)
    started = len(runner.started)
    # A weigh-in just happened: the filter waits.
    b.gate.last_request = bridge.time.monotonic()
    assert not b.apply_acl()
    assert len(runner.started) == started
    b.gate.last_request -= bridge.ACL_QUIET_TIME + 1
    assert b.apply_acl()
    assert len(runner.started) == started + 2  # hostapd and dnsmasq restarted
    assert "macaddr_acl=1" in (tmp_path / "hostapd.conf").read_text()
    assert (tmp_path / "hostapd.accept").read_text() == SCALE + "\n"
    assert not b.apply_acl()
    assert len(runner.started) == started + 2  # nothing more to do


def test_pairing_to_the_bridge_lets_the_new_scale_in(tmp_path: Path) -> None:
    runner = FakeRunner(ssids_seen=[[("Aria 0A1B2C", 6)], [("Aria 0A1B2C", 6)]])
    b = make_bridge(tmp_path, runner)
    b.access_point.start()
    b.gate.learn(SCALE)
    b.apply_acl(force=True)
    assert b.access_point.applied_acl == [SCALE]
    b.pairer._send = FakeScale()
    b.pairer._fetch_page = page

    # Pairing to another network doesn't open the door.
    b.pairer.run("Home", "hunter22", timeout=30)
    assert not b.gate.learning

    b.pairer.run("AriaBridge", "s3cret-pass", timeout=30)
    assert b.pairer.status.state == "done"
    assert b.gate.learning
    # Opening the Wi-Fi doesn't wait for quiet: the new scale is about to join.
    b.gate.last_request = bridge.time.monotonic()
    assert b.apply_acl()
    assert b.access_point.applied_acl is None


def test_status_and_api_never_show_the_key(tmp_path: Path, socket_enabled) -> None:
    b = make_bridge(tmp_path, FakeRunner())
    b.access_point.start()
    api = _start(bridge._FreebindServer(("127.0.0.1", 0), bridge.make_api_handler(b)))
    try:
        conn = http.client.HTTPConnection("127.0.0.1", api.server_port)

        def call(method: str, path: str, body=None):
            conn.request(method, path, body=None if body is None else json.dumps(body))
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read())

        status, reply = call("POST", "/relay", {"path": RELAY})
        assert status == 200
        assert reply["ok"] and reply["scales"]["relay"] and reply["firewall"]["active"]
        assert call("POST", "/relay", {"path": "../etc"})[0] == 400
        assert call("POST", "/relay", ["not", "an", "object"])[0] == 400

        for path in ("/status", "/scales", "/adapters"):
            status, reply = call("GET", path)
            assert status == 200
            assert "ab12ab12" not in json.dumps(reply)

        b.gate.learn(SCALE)
        status, reply = call("POST", "/scales", {"keep": [], "learn": False})
        assert status == 200 and reply["scales"]["allowed"] == []
        assert call("POST", "/scales", {"keep": "all"})[0] == 400
    finally:
        api.shutdown()


# -- the firewall -----------------------------------------------------------------


class FailingRunner(FakeRunner):
    def __init__(self, failing: tuple[str, ...]) -> None:
        super().__init__()
        self.failing = failing

    def run(self, *cmd: str, check: bool = True, timeout: float = 30) -> str:
        if cmd[0] in self.failing:
            self.commands.append(cmd)
            if check:
                raise bridge.BridgeError(f"{cmd[0]} failed: Operation not supported")
            return ""
        return super().run(*cmd, check=check, timeout=timeout)


def test_firewall_ruleset() -> None:
    rules = bridge.Firewall(FakeRunner(), Path(".")).ruleset("wlan1")
    assert rules.startswith("table inet aria_bridge\ndelete table inet aria_bridge\n")
    assert "policy accept" in rules  # our table never accepts for anyone else
    assert 'iifname "wlan1" jump from_scale_network' in rules
    assert "udp dport 67 accept" in rules
    assert "ip daddr 10.240.0.1 udp dport 53 accept" in rules
    assert "ip daddr 10.240.0.1 tcp dport { 53, 80 } accept" in rules
    assert 'iifname != { "wlan1", "lo" } ip daddr 10.240.0.0/24 drop' in rules
    for rule in ('iifname "wlan1" drop', 'oifname "wlan1" drop', "ip saddr 10.240.0.0/24 drop"):
        assert rule in rules


def test_firewall_nft_and_removal(tmp_path: Path) -> None:
    runner = FakeRunner()
    fw = bridge.Firewall(runner, tmp_path)
    fw.apply("wlan1")
    assert fw.info() == {"active": True, "backend": "nftables", "error": None}
    fw.remove()
    assert runner.commands[-1] == ("nft", "delete", "table", "inet", "aria_bridge")
    # Only our own table is ever named.
    assert all("aria_bridge" in " ".join(c) or c[:2] == ("nft", "-f") for c in runner.commands)


def test_firewall_falls_back_to_iptables(tmp_path: Path) -> None:
    runner = FailingRunner(("nft",))
    fw = bridge.Firewall(runner, tmp_path)
    fw.apply("wlan1")
    assert fw.backend == "iptables"
    ipt = [c for c in runner.commands if c[0] in ("iptables", "ip6tables")]
    jumps = [c for c in ipt if "-I" in c]
    assert jumps == [
        ("iptables", "-I", "INPUT", "1", "-j", "ARIA_BRIDGE_IN"),
        ("iptables", "-I", "FORWARD", "1", "-j", "ARIA_BRIDGE_FWD"),
        ("ip6tables", "-I", "INPUT", "1", "-j", "ARIA_BRIDGE_IN"),
        ("ip6tables", "-I", "FORWARD", "1", "-j", "ARIA_BRIDGE_FWD"),
    ]
    # Every other change is inside our own chains.
    for cmd in ipt:
        if cmd[1] in ("-A", "-F", "-X", "-N"):
            assert cmd[2].startswith("ARIA_BRIDGE_"), cmd
        elif cmd[1] == "-D":
            assert cmd[-1].startswith("ARIA_BRIDGE_"), cmd
    runner.commands.clear()
    fw.remove()
    assert ("iptables", "-X", "ARIA_BRIDGE_IN") in runner.commands
    assert all(
        c[-1].startswith("ARIA_BRIDGE_") or c[2].startswith("ARIA_BRIDGE_") for c in runner.commands
    )


def test_firewall_failure_keeps_the_network_off(tmp_path: Path, caplog) -> None:
    """Fail closed: without a firewall the scale's Wi-Fi never starts."""
    runner = FailingRunner(("nft", "iptables", "ip6tables"))
    b = make_bridge(tmp_path, runner)
    with pytest.raises(bridge.FirewallError, match="stays off"):
        b.access_point.start()
    assert not b.access_point.running
    # The radio was never touched: no hostapd, no dnsmasq, no address.
    started = [c[0] for c in runner.started]
    assert "hostapd" not in started and "dnsmasq" not in started
    assert not (tmp_path / "hostapd.conf").exists()
    info = b.security()["firewall"]
    assert not info["active"]
    assert "nftables" in info["error"] and "iptables" in info["error"]
    assert "stays off" in b.status()["network"]["error"]
    assert "stays off until this is fixed" in caplog.text


def test_firewall_failure_is_retried_quietly_and_recovers(
    tmp_path: Path, caplog, monkeypatch
) -> None:
    runner = FailingRunner(("nft", "iptables", "ip6tables"))
    b = make_bridge(tmp_path, runner)
    monkeypatch.setattr(b, "sys_net", tmp_path / "sys_net")
    (tmp_path / "sys_net" / b.ap_radio.interface).mkdir(parents=True)
    now = [1000.0]
    monkeypatch.setattr(bridge.time, "monotonic", lambda: now[0])
    with pytest.raises(bridge.FirewallError):
        b.access_point.start()
    attempts = lambda: sum(1 for c in runner.commands if c[:2] == ("nft", "-f"))  # noqa: E731
    assert attempts() == 1

    # Checked every few seconds, but retried only once a minute, logged once.
    caplog.clear()
    now[0] += 5
    b.check()
    assert attempts() == 1 and not b.access_point.running
    now[0] += bridge.FIREWALL_RETRY
    b.check()
    assert attempts() == 2 and not b.access_point.running
    assert "Could not set up the firewall" not in caplog.text
    assert "stopped unexpectedly" not in caplog.text

    # Once the firewall works again, the network comes back.
    runner.failing = ()
    now[0] += bridge.FIREWALL_RETRY
    b.check()
    assert b.access_point.running
    assert b.security()["firewall"] == {"active": True, "backend": "nftables", "error": None}


def test_firewall_follows_the_adapter(tmp_path: Path) -> None:
    runner = FakeRunner()
    b = make_bridge(tmp_path, runner)
    b.access_point.start()
    b.use("wlan1")
    b.access_point.start()
    assert 'iifname "wlan1"' in (tmp_path / "firewall.nft").read_text()
    assert 'iifname "wlan0"' not in (tmp_path / "firewall.nft").read_text()
    assert b.gate.interface == "wlan1"


def test_concurrent_learning_adds_one_scale(tmp_path: Path) -> None:
    gate = bridge.ScaleGate(tmp_path)
    macs = [f"02:00:00:00:00:{i:02x}" for i in range(20)]
    threads = [threading.Thread(target=gate.learn, args=(m,)) for m in macs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(gate.acl()) == 1

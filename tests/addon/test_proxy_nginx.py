"""The Redirect Proxy app's nginx config, run for real against a fake Home Assistant.

Skipped where nginx isn't installed (GitHub's Ubuntu runners have it).
"""

from __future__ import annotations

from collections.abc import Iterator
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import time
from typing import ClassVar

import pytest

TEMPLATE = Path(__file__).parents[2] / "aria_reborn_proxy" / "nginx.conf.template"
RELAY = "/api/aria_reborn/relay/" + "ab12" * 12

pytestmark = pytest.mark.skipif(shutil.which("nginx") is None, reason="nginx not installed")


class FakeHomeAssistant(BaseHTTPRequestHandler):
    serves: ClassVar[set[str]] = set()
    seen: ClassVar[list[tuple[str, str, bytes, dict[str, str]]]] = []

    def _answer(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        FakeHomeAssistant.seen.append((self.command, self.path, body, dict(self.headers)))
        ok = self.path.split("?")[0] in self.serves
        data = b"OK:" + body if ok else b"404: Not Found"
        self.send_response(200 if ok else 404)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = _answer

    def log_message(self, *args) -> None:
        pass


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def proxy(tmp_path: Path, socket_enabled) -> Iterator:
    ha = ThreadingHTTPServer(("127.0.0.1", 0), FakeHomeAssistant)
    threading.Thread(target=ha.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    FakeHomeAssistant.seen = []
    procs: list[subprocess.Popen] = []
    port = _free_port()

    def start(relay: str) -> None:
        for p in procs:
            p.terminate()
            p.wait()
        conf = (
            TEMPLATE.read_text()
            .replace("__HA_URL__", f"http://127.0.0.1:{ha.server_port}")
            .replace("__RELAY__", relay)
            .replace("listen 80 default_server", f"listen 127.0.0.1:{port} default_server")
            .replace("/tmp/nginx", str(tmp_path / "nginx"))
        )
        (tmp_path / "nginx.conf").write_text(conf)
        procs.append(
            subprocess.Popen(
                ["nginx", "-c", str(tmp_path / "nginx.conf"), "-g", "daemon off;"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        )
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
                return
            except OSError:
                time.sleep(0.05)
        raise RuntimeError("nginx didn't start")

    def request(method: str, path: str, body: bytes | None = None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(method, path, body=body, headers={"Host": "www.fitbit.com", **(headers or {})})
        resp = conn.getresponse()
        return resp.status, resp.read()

    yield start, request
    for p in procs:
        p.terminate()
        p.wait()
    ha.shutdown()


def _paths() -> list[str]:
    return [path for _m, path, _b, _h in FakeHomeAssistant.seen]


def test_uses_the_relay_path(proxy) -> None:
    start, request = proxy
    FakeHomeAssistant.serves = {RELAY + "/scale/upload", RELAY + "/scale/register"}
    start(RELAY)
    assert request("POST", "/scale/upload", b"weigh-in") == (200, b"OK:weigh-in")
    assert _paths() == [RELAY + "/scale/upload"]
    headers = {k.lower() for k in FakeHomeAssistant.seen[-1][3]}
    assert "x-forwarded-for" not in headers
    request("GET", "/scale/register?serialNumber=20F85E0A1B2C&ssid=Home")
    assert _paths()[-1] == RELAY + "/scale/register?serialNumber=20F85E0A1B2C&ssid=Home"


def test_falls_back_for_an_older_integration(proxy) -> None:
    start, request = proxy
    FakeHomeAssistant.serves = {"/scale/upload"}
    start(RELAY)
    assert request("POST", "/scale/upload", b"weigh-in") == (200, b"OK:weigh-in")
    assert [(p, b) for _m, p, b, _h in FakeHomeAssistant.seen] == [
        (RELAY + "/scale/upload", b"weigh-in"),
        ("/scale/upload", b"weigh-in"),
    ]


def test_without_a_relay_path_yet(proxy) -> None:
    start, request = proxy
    FakeHomeAssistant.serves = {"/scale/upload"}
    start("")
    assert request("POST", "/scale/upload", b"w") == (200, b"OK:w")
    assert _paths() == ["/scale/upload"]


@pytest.mark.parametrize(
    "path", ["/", "/api/states", "/scale/setup", "/scale/uploadx", "/scale/upload/../../api"]
)
def test_passes_nothing_else(proxy, path: str) -> None:
    start, request = proxy
    start(RELAY)
    assert request("GET", path)[0] == 404
    assert FakeHomeAssistant.seen == []


def test_refuses_huge_bodies(proxy) -> None:
    start, request = proxy
    start(RELAY)
    assert request("POST", "/scale/upload", b"x" * 70000)[0] == 413
    assert FakeHomeAssistant.seen == []

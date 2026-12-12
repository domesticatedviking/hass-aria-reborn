"""Tests for the Wi-Fi setup helper script."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import re

_spec = importlib.util.spec_from_file_location(
    "aria_wifi_setup", Path(__file__).parents[1] / "tools" / "aria_wifi_setup.py"
)
wifi = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wifi)


def test_token_format() -> None:
    assert re.fullmatch(r"[A-Z0-9]{6}-[A-Z0-9]{9}", wifi.make_token())


def test_request_escapes_values() -> None:
    request = wifi.build_request("192.168.240.1", "My Wi-Fi & co", "p@ss w0rd!", "AAAAAA-BBBBBBBBB")
    assert request.full_url == (
        "http://192.168.240.1/scale/setup?ssid=My+Wi-Fi+%26+co&custom_password=p%40ss+w0rd%21"
    )
    assert request.get_header("Cookie") == "token=AAAAAA-BBBBBBBBB"


def test_dry_run(capsys) -> None:
    args = ["--ssid", "home", "--password", "secret123", "--dry-run", "--token", "T"]
    assert wifi.main(args) == 0
    out = capsys.readouterr().out
    assert "GET http://192.168.240.1/scale/setup?ssid=home&custom_password=secret123" in out
    assert "Cookie: token=T" in out

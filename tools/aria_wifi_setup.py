#!/usr/bin/env python3
"""Send new Wi-Fi settings to a 1st generation Fitbit Aria scale.

Fitbit's setup website no longer works, but the scale itself still accepts
Wi-Fi settings over its own temporary access point. This script does what
that website used to do. It only needs Python 3.8+ and its standard library.

1. Put the scale in setup mode: take out one battery, wait 10 seconds, put it
   back. The display shows "HI :)", a version number, then "SETUP ACTIVE".
   (If it goes straight to weighing instead, step on it once; that makes it
   drop its old Wi-Fi settings and enter setup mode.)
2. On a laptop, join the open Wi-Fi network named "Aria XXXXXX".
3. Run:  python3 aria_wifi_setup.py
   and enter the network name and password the scale should use.

The scale only supports 2.4 GHz networks using WPA/WPA2-Personal (or open
networks). It cannot join 5 GHz-only or WPA3-only networks.
"""

from __future__ import annotations

import argparse
import getpass
import secrets
import string
import sys
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_HOST = "192.168.240.1"


def make_token() -> str:
    """Return a token in the format fitbit.com used (``XXXXXX-XXXXXXXXX``).

    Fitbit used it to link the scale to an account. Aria Reborn accepts any
    token, so a random one is fine.
    """
    alphabet = string.ascii_uppercase + string.digits

    def pick(n: int) -> str:
        return "".join(secrets.choice(alphabet) for _ in range(n))

    return f"{pick(6)}-{pick(9)}"


def build_request(host: str, ssid: str, password: str, token: str) -> urllib.request.Request:
    """Build the request the scale's setup page expects."""
    query = urllib.parse.urlencode({"ssid": ssid, "custom_password": password})
    return urllib.request.Request(
        f"http://{host}/scale/setup?{query}",
        headers={"Cookie": f"token={token}"},
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Send Wi-Fi settings to a Fitbit Aria in setup mode.",
        epilog="Join the scale's 'Aria XXXXXX' Wi-Fi network before running this.",
    )
    parser.add_argument("--ssid", help="network name for the scale to join")
    parser.add_argument(
        "--password",
        help="network password (prompted for if omitted; leave empty for an open network)",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help="scale address (default: %(default)s)")
    parser.add_argument("--token", help="registration token (default: random)")
    parser.add_argument(
        "--dry-run", action="store_true", help="print the request instead of sending it"
    )
    args = parser.parse_args(argv)

    ssid = args.ssid or input("Wi-Fi network name (SSID): ").strip()
    if not ssid:
        parser.error("a network name is required")
    password = (
        args.password
        if args.password is not None
        else getpass.getpass("Wi-Fi password (blank for an open network): ")
    )
    if password and not 8 <= len(password) <= 63:
        print("Warning: WPA passwords are normally 8-63 characters.", file=sys.stderr)

    request = build_request(args.host, ssid, password, args.token or make_token())

    if args.dry_run:
        print(f"GET {request.full_url}")
        for name, value in request.header_items():
            print(f"{name}: {value}")
        return 0

    print(f"Sending settings for {ssid!r} to the scale at {args.host} ...")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            body = response.read().decode(errors="replace").strip()
    except urllib.error.HTTPError as err:
        print(f"The scale answered with HTTP {err.code}: {err.reason}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        print(
            f"Could not reach the scale at {args.host}: {err}\n"
            "Is this computer connected to the scale's 'Aria XXXXXX' network, "
            "and does the scale show SETUP ACTIVE?",
            file=sys.stderr,
        )
        return 1

    print("The scale accepted the settings.")
    if body:
        print(f"Scale replied: {body}")
    print(
        "It will now leave setup mode and join the network. If it shows an error\n"
        "instead of a weight on the next weigh-in, check the network name and\n"
        "password, that the network is 2.4 GHz WPA2, and that www.fitbit.com\n"
        "is redirected to Home Assistant (see the README)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

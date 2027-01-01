"""Only the bridge (or the Redirect Proxy) may send the scale's requests.

These tests send requests the way the LAN, the internet (port forward), a
Cloudflare tunnel, Home Assistant Cloud, an NGINX or Tailscale reverse proxy and
the relays themselves would, and check that only the relays get through.

The test client always connects from 127.0.0.1, so requests "from" other
machines patch the socket's peer address that the integration reads.
"""

from __future__ import annotations

from contextlib import contextmanager
from ipaddress import ip_address
import logging
from typing import Any
from unittest.mock import MagicMock, patch

from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.aria_reborn import relay
from custom_components.aria_reborn.bridge_client import BridgeUnavailable
from custom_components.aria_reborn.const import CONF_SCALE_UNIT, DOMAIN

from .conftest import make_upload, relay_path

HA_LAN_IP = "192.168.1.50"
LAN_PEER = ("192.168.1.26", HA_LAN_IP)
INTERNET_PEER = ("203.0.113.9", HA_LAN_IP)  # a router port forward
# The Cloudflared and NGINX apps run on the Supervisor's network.
APP_NETWORK_PEER = ("172.30.33.4", "172.30.32.1")
IPV6_APP_PEER = ("fd0c:ac1e:2100::4", "fd0c:ac1e:2100::1")

# What Cloudflare's edge adds; cloudflared passes them on unchanged.
CLOUDFLARE_HEADERS = {
    "CF-Connecting-IP": "198.51.100.7",
    "X-Forwarded-For": "198.51.100.7",
    "X-Forwarded-Proto": "https",
    "CF-Ray": "8c1a2b3c4d5e6f70-AMS",
    "CF-Visitor": '{"scheme":"https"}',
    "CDN-Loop": "cloudflare",
}
NGINX_HEADERS = {"X-Forwarded-For": "198.51.100.7", "X-Real-IP": "198.51.100.7"}

ALL_METHODS = ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD")


@contextmanager
def from_peer(peer: tuple[str, str]):
    """Make requests look like they arrive from another address."""
    with patch.object(
        relay, "peer_addresses", return_value=(ip_address(peer[0]), ip_address(peer[1]))
    ):
        yield


async def _setup(hass: HomeAssistant, http_config: dict[str, Any] | None = None):
    assert await async_setup_component(hass, "http", {"http": http_config or {}})
    entry = MockConfigEntry(domain=DOMAIN, options={CONF_SCALE_UNIT: "kg"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _issues(hass: HomeAssistant) -> set[str]:
    registry = ir.async_get(hass)
    return {issue_id for (domain, issue_id) in registry.issues if domain == DOMAIN}


# -- the old public routes ----------------------------------------------------


@pytest.mark.parametrize("path", ["/scale/upload", "/scale/register", "/scale/validate"])
@pytest.mark.parametrize(
    ("peer", "headers"),
    [
        (LAN_PEER, {}),
        (INTERNET_PEER, {}),
        (APP_NETWORK_PEER, CLOUDFLARE_HEADERS),
        (("127.0.0.1", "127.0.0.1"), {}),  # even the machine itself
    ],
    ids=["lan", "internet", "tunnel", "loopback"],
)
async def test_public_routes_are_gone(
    hass: HomeAssistant, hass_client_no_auth, path: str, peer, headers
) -> None:
    await _setup(hass, {"use_x_forwarded_for": True, "trusted_proxies": ["127.0.0.1"]})
    client = await hass_client_no_auth()
    with from_peer(peer):
        for method in ALL_METHODS:
            resp = await client.request(method, path, data=make_upload([]), headers=headers)
            assert resp.status == 404, (method, path)
    assert not hass.states.async_all("sensor")


async def test_public_route_404_matches_unknown_path(
    hass: HomeAssistant, hass_client_no_auth
) -> None:
    """A scanner can't tell the routes exist."""
    await _setup(hass)
    client = await hass_client_no_auth()
    with from_peer(LAN_PEER):
        gone = await client.post("/scale/upload", data=make_upload([]))
        unknown = await client.post("/scale/nothing-here", data=make_upload([]))
    assert gone.status == unknown.status == 404
    assert await gone.text() == await unknown.text()


# -- the relay path -------------------------------------------------------------


async def test_bridge_gets_through(hass: HomeAssistant, hass_client_no_auth) -> None:
    """The bridge connects from 127.0.0.1 with no proxy headers."""
    await _setup(hass)
    client = await hass_client_no_auth()
    path = await relay_path(hass)
    resp = await client.post(path + "/scale/upload", data=make_upload([]))
    assert resp.status == 200
    assert (await client.get(path + "/scale/validate")).status == 200
    resp = await client.get(path + "/scale/register?serialNumber=20F85E0A1B2C&ssid=AriaBridge")
    assert resp.status == 200


async def test_relay_proxy_app_gets_through(hass: HomeAssistant, hass_client_no_auth) -> None:
    """The Redirect Proxy app connects from the Supervisor's network."""
    await _setup(hass)
    client = await hass_client_no_auth()
    path = await relay_path(hass)
    for peer in (APP_NETWORK_PEER, IPV6_APP_PEER, (HA_LAN_IP, HA_LAN_IP)):
        with from_peer(peer):
            resp = await client.post(path + "/scale/upload", data=make_upload([]))
            assert resp.status == 200, peer


@pytest.mark.parametrize(
    ("peer", "headers"),
    [
        (LAN_PEER, {}),
        (INTERNET_PEER, {}),
        (APP_NETWORK_PEER, CLOUDFLARE_HEADERS),  # Cloudflared app
        (APP_NETWORK_PEER, NGINX_HEADERS),  # NGINX / Nginx Proxy Manager apps
        (("127.0.0.1", "127.0.0.1"), {"X-Forwarded-For": "100.64.0.9"}),  # Tailscale
        (("127.0.0.1", "127.0.0.1"), {"Forwarded": "for=198.51.100.7"}),
        (("127.0.0.1", "127.0.0.1"), {"Via": "1.1 proxy"}),
        (("127.0.0.1", "127.0.0.1"), {"CF-Connecting-IP": "198.51.100.7"}),
        (("127.0.0.1", "127.0.0.1"), {"X-Real-IP": "198.51.100.7"}),
    ],
    ids=[
        "lan",
        "internet",
        "cloudflare-tunnel",
        "nginx",
        "tailscale",
        "forwarded",
        "via",
        "cf-connecting-ip",
        "x-real-ip",
    ],
)
async def test_even_the_right_key_is_refused_from_outside(
    hass: HomeAssistant, hass_client_no_auth, peer, headers
) -> None:
    """If the key ever leaked, it still can't be used from outside the machine."""
    # Trusting the proxy makes Home Assistant accept X-Forwarded-For and rewrite
    # the client address: the integration must not be fooled by that.
    await _setup(
        hass,
        {"use_x_forwarded_for": True, "trusted_proxies": ["127.0.0.1", "172.30.33.0/24"]},
    )
    client = await hass_client_no_auth()
    path = await relay_path(hass)
    with from_peer(peer):
        for method, endpoint in (("POST", "upload"), ("GET", "register"), ("GET", "validate")):
            resp = await client.request(
                method, f"{path}/scale/{endpoint}", data=make_upload([]), headers=headers
            )
            assert resp.status == 404, (method, endpoint)
    assert not hass.states.async_all("sensor")


async def test_tunnel_without_trusted_proxies_is_refused(
    hass: HomeAssistant, hass_client_no_auth
) -> None:
    """Without use_x_forwarded_for, Home Assistant itself refuses proxied requests."""
    await _setup(hass)
    client = await hass_client_no_auth()
    path = await relay_path(hass)
    resp = await client.post(
        path + "/scale/upload", data=make_upload([]), headers=CLOUDFLARE_HEADERS
    )
    assert resp.status == 400  # Home Assistant's own answer; nothing is recorded
    assert not hass.states.async_all("sensor")


async def test_home_assistant_cloud_is_refused(hass: HomeAssistant, hass_client_no_auth) -> None:
    """Nabu Casa remote access arrives inside Home Assistant, with no proxy headers."""
    await _setup(hass)
    client = await hass_client_no_auth()
    path = await relay_path(hass)
    # Home Assistant Cloud marks its requests with a context variable.
    cloud = MagicMock()
    cloud.is_cloud_request.get.return_value = True
    with patch.object(relay, "remote", cloud):
        resp = await client.post(path + "/scale/upload", data=make_upload([]))
    assert resp.status == 404


@pytest.mark.parametrize(
    "suffix",
    [
        "/scale/setup",
        "/scale/%2e%2e/%2e%2e/api/config",
        "/scale/upload/extra",
        "/../../api/config",
    ],
)
async def test_only_the_three_endpoints(
    hass: HomeAssistant, hass_client_no_auth, suffix: str
) -> None:
    await _setup(hass)
    client = await hass_client_no_auth()
    resp = await client.post(await relay_path(hass) + suffix, data=make_upload([]))
    assert resp.status in (404, 400)
    assert resp.status != 200


async def test_wrong_key_or_method(hass: HomeAssistant, hass_client_no_auth) -> None:
    await _setup(hass)
    client = await hass_client_no_auth()
    path = await relay_path(hass)
    wrong = path[:-4] + ("0000" if not path.endswith("0000") else "1111")
    assert (await client.post(wrong + "/scale/upload", data=make_upload([]))).status == 404
    assert (await client.post(relay.RELAY_PREFIX + "/scale/upload")).status == 404
    assert (await client.get(path + "/scale/upload")).status == 404
    assert (await client.put(path + "/scale/upload")).status == 404
    assert (await client.post(path + "/scale/validate")).status == 404


async def test_key_is_kept_and_replaced_on_removal(
    hass: HomeAssistant, hass_client_no_auth
) -> None:
    entry = await _setup(hass)
    key = hass.data[relay.DATA_RELAY].key
    assert len(key) == 48
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert hass.data[relay.DATA_RELAY].key == key

    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    entry = MockConfigEntry(domain=DOMAIN, options={CONF_SCALE_UNIT: "kg"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert hass.data[relay.DATA_RELAY].key != key


async def test_key_is_never_logged(
    hass: HomeAssistant, hass_client_no_auth, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    await _setup(hass)
    client = await hass_client_no_auth()
    path = await relay_path(hass)
    key = hass.data[relay.DATA_RELAY].key
    await client.post(path + "/scale/upload", data=make_upload([]))
    with from_peer(LAN_PEER):
        await client.post(path + "/scale/upload", data=make_upload([]))
    logging.getLogger("aiohttp.access").info("GET %s", path)
    logging.getLogger("homeassistant.helpers.http").debug("Serving %s", path)
    # The test harness's fake storage logs what it writes; Home Assistant doesn't.
    logged = [
        r.getMessage()
        for r in caplog.records
        if r.name != "pytest_homeassistant_custom_component.common"
    ]
    assert any("<relay key>" in m for m in logged)
    assert not _debug_leaks(caplog, key)


# -- telling the user an app needs updating -------------------------------------


async def test_outdated_relays_are_reported(hass: HomeAssistant, hass_client_no_auth) -> None:
    await _setup(hass)
    client = await hass_client_no_auth()

    # From the LAN or a tunnel: refused quietly.
    with from_peer(LAN_PEER):
        await client.post("/scale/upload", data=make_upload([]))
    with from_peer(APP_NETWORK_PEER):
        await client.post("/scale/upload", data=make_upload([]), headers=CLOUDFLARE_HEADERS)
    assert _issues(hass) == set()

    # An old Wi-Fi Bridge (127.0.0.1) and an old Redirect Proxy (app network).
    await client.post("/scale/upload", data=make_upload([]))
    with from_peer(APP_NETWORK_PEER):
        await client.post("/scale/upload", data=make_upload([]))
    assert _issues(hass) == {relay.ISSUE_BRIDGE_OUTDATED, relay.ISSUE_PROXY_OUTDATED}

    # The updated proxy's first request clears its notice.
    with from_peer(APP_NETWORK_PEER):
        await client.post(await relay_path(hass) + "/scale/upload", data=make_upload([]))
    assert _issues(hass) == {relay.ISSUE_BRIDGE_OUTDATED}


async def test_key_is_pushed_to_the_bridge(hass: HomeAssistant, no_bridge_for_relay_key) -> None:
    no_bridge_for_relay_key.side_effect = None
    no_bridge_for_relay_key.return_value = {
        "ok": True,
        "firewall": {"active": True, "backend": "nftables", "error": None},
        "scales": {"allowed": [], "learning": True, "relay": True},
    }
    await _setup(hass)
    no_bridge_for_relay_key.assert_called_with(await relay_path(hass))
    assert _issues(hass) == set()


async def test_old_bridge_and_firewall_problems_are_reported(
    hass: HomeAssistant, no_bridge_for_relay_key
) -> None:
    no_bridge_for_relay_key.side_effect = BridgeUnavailable("not found", status=404)
    await _setup(hass)
    assert _issues(hass) == {relay.ISSUE_BRIDGE_OUTDATED}

    no_bridge_for_relay_key.side_effect = None
    no_bridge_for_relay_key.return_value = {
        "ok": True,
        "firewall": {"active": False, "backend": None, "error": "nft: not supported"},
    }
    pusher = relay.KeyPusher(hass, hass.data[relay.DATA_RELAY])
    await pusher.async_push()
    assert _issues(hass) == {relay.ISSUE_FIREWALL}
    issue = ir.async_get(hass).async_get_issue(DOMAIN, relay.ISSUE_FIREWALL)
    assert issue.severity == ir.IssueSeverity.ERROR
    assert issue.translation_placeholders == {"error": "nft: not supported"}

    # Fixed: the repair goes away on the next push.
    no_bridge_for_relay_key.return_value = {
        "ok": True,
        "firewall": {"active": True, "backend": "nftables", "error": None},
    }
    await pusher.async_push()
    assert _issues(hass) == set()


async def test_no_bridge_installed_is_quiet(hass: HomeAssistant) -> None:
    """Option B users have no bridge: nothing to report."""
    await _setup(hass)
    assert _issues(hass) == set()


# -- the relay path for the Redirect Proxy app --------------------------------


async def test_relay_key_endpoint_needs_an_administrator(
    hass: HomeAssistant, hass_client, hass_client_no_auth, hass_read_only_user
) -> None:
    await _setup(hass)
    anonymous = await hass_client_no_auth()
    assert (await anonymous.get("/api/aria_reborn/relay_key")).status == 401
    admin = await hass_client()
    resp = await admin.get("/api/aria_reborn/relay_key")
    assert resp.status == 200
    assert (await resp.json())["path"] == await relay_path(hass)


async def test_relay_key_endpoint_refuses_non_admins(
    hass: HomeAssistant, hass_client, hass_read_only_access_token
) -> None:
    await _setup(hass)
    client = await hass_client(hass_read_only_access_token)
    assert (await client.get("/api/aria_reborn/relay_key")).status == 401


# -- allowed scales ---------------------------------------------------------------


SECURITY = {
    "firewall": {"active": True, "backend": "nftables", "error": None},
    "scales": {
        "allowed": [{"mac": "20:f8:5e:0a:1b:2c", "added": 1767225600, "last_seen": 1767229200}],
        "learning": False,
        "learn_until": None,
        "relay": True,
    },
}


class FakeScales:
    def __init__(self) -> None:
        self.saved: list[tuple[list[str], bool]] = []

    def __call__(self, hass: HomeAssistant) -> FakeScales:
        return self

    async def scales(self) -> dict[str, Any]:
        return SECURITY

    async def set_scales(self, keep: list[str], learn: bool = False) -> dict[str, Any]:
        self.saved.append((keep, learn))
        allowed = [s for s in SECURITY["scales"]["allowed"] if s["mac"] in keep]
        return {**SECURITY, "scales": {**SECURITY["scales"], "allowed": allowed}}


async def test_allowed_scales_step(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    fake = FakeScales()
    with patch("custom_components.aria_reborn.config_flow.BridgeClient", fake):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "scales"}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["description_placeholders"]["allowed"] == "20:f8:5e:0a:1b:2c"
        assert result["description_placeholders"]["firewall"] == "On (nftables)."
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"keep": [], "learn": False}
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "scales_saved"
    assert fake.saved == [([], False)]
    assert "next device" in result["description_placeholders"]["learning"]


async def test_allowed_scales_with_old_bridge(hass: HomeAssistant) -> None:
    entry = await _setup(hass)

    class Old(FakeScales):
        async def scales(self) -> dict[str, Any]:
            raise BridgeUnavailable("not found", status=404)

    with patch("custom_components.aria_reborn.config_flow.BridgeClient", Old()):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "scales"}
        )
    assert result["reason"] == "bridge_outdated"


def _debug_leaks(caplog, key):  # pragma: no cover
    return [
        (r.name, r.getMessage()[:200])
        for r in caplog.records
        if key in r.getMessage() and r.name != "pytest_homeassistant_custom_component.common"
    ]


# -- other reverse proxies (installs without the apps) -------------------------


async def test_other_reverse_proxy_step(hass: HomeAssistant, hass_client_no_auth) -> None:
    entry = await _setup(hass)
    path = await relay_path(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "relay"}
    )
    assert result["description_placeholders"]["path"] == path
    assert f"rewrite ^ {path}$uri break;" in result["description_placeholders"]["nginx"]

    for bad, error in (("not-an-ip", "invalid_sources"), ("0.0.0.0/0", "sources_too_wide")):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"relay_sources": bad}
        )
        assert result["errors"] == {"relay_sources": error}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"relay_sources": "192.168.1.20, 10.9.0.0/16"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options["relay_sources"] == ["192.168.1.20/32", "10.9.0.0/16"]
    assert entry.options[CONF_SCALE_UNIT] == "kg"

    client = await hass_client_no_auth()
    # The listed proxy gets through with the key...
    with from_peer(("192.168.1.20", HA_LAN_IP)):
        assert (await client.post(path + "/scale/upload", data=make_upload([]))).status == 200
        # ...but not with proxy headers, and not on the public routes.
        resp = await client.post(
            path + "/scale/upload", data=make_upload([]), headers={"Via": "1.1 x"}
        )
        assert resp.status == 404
        assert (await client.post("/scale/upload", data=make_upload([]))).status == 404
    # Other LAN machines still can't.
    with from_peer(LAN_PEER):
        assert (await client.post(path + "/scale/upload", data=make_upload([]))).status == 404


async def test_firewall_wording(hass: HomeAssistant) -> None:
    from custom_components.aria_reborn.config_flow import _scales_summary

    def summary(firewall):
        return _scales_summary({**SECURITY, "firewall": firewall})["firewall"]

    assert summary({"active": True, "backend": "iptables"}) == "On (iptables)."
    assert "isn't running" in summary({"active": False, "error": None})
    assert "nft: nope" in summary({"active": False, "error": "nft: nope"})
    assert "network is off" in summary({"active": False, "error": "nft: nope"})

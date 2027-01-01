# Security

The Fitbit Aria can't be updated and only speaks plain HTTP, so it can't prove
who it is. Aria Reborn therefore trusts only the **relay** in front of it (the
Wi-Fi Bridge app, the Redirect Proxy app, or a reverse proxy you set up), and
makes sure nothing else can pretend to be the scale. This holds however Home
Assistant is reached from outside: a router port forward, Home Assistant Cloud
(Nabu Casa), a Cloudflare or Tailscale tunnel, or an NGINX reverse proxy.

From version 0.4.0:

## 1. Home Assistant answers the scale only through the relay

- The public routes `/scale/upload`, `/scale/register` and `/scale/validate`
  answer **404** to everyone, for every method. The reply is the same as for
  a path that doesn't exist.
- The scale's requests are served only on
  `/api/aria_reborn/relay/<key>/scale/...`. The key is 192 random bits, made
  when the integration is set up and kept in Home Assistant's storage.
  It is compared in constant time.
- Even with the right key, a request gets a 404 if:
  - it carries a header that a proxy, tunnel or CDN adds: `X-Forwarded-For`,
    `Forwarded`, `X-Real-IP`, `Via`, `CF-Connecting-IP`, `CF-Ray`, `CDN-Loop`,
    `True-Client-IP` and similar. Cloudflare's edge adds several of these,
    and cloudflared passes them on unchanged;
  - it came through Home Assistant Cloud;
  - the connection doesn't come from this machine, from the Supervisor's
    network for apps (`172.30.32.0/23`, `fd0c:ac1e:2100::/48`) or from an
    address you allowed under **Configure → Other reverse proxies**.

  The check uses the socket's real peer address, not the client address Home
  Assistant works out. So `use_x_forwarded_for` and `trusted_proxies` can't
  be used to get around it. With a tunnel and without `use_x_forwarded_for`,
  Home Assistant itself answers 400 before the integration sees the request.
- The key reaches the Wi-Fi Bridge over `127.0.0.1` only. The Redirect Proxy
  app reads it from Home Assistant through the Supervisor, at an endpoint only
  for administrators. The bridge's status API never returns it. The
  integration removes it from aiohttp's access log and from Home Assistant's
  "Serving …" debug message, the only places that would log it (both are off
  by default).

**Why a secret path rather than checking that requests come from 127.0.0.1?**
An address check alone depends on where each tunnel or proxy runs. The
Cloudflared app runs on the Supervisor's network; Tailscale, Home Assistant
Cloud and any plain TCP tunnel arrive from this machine itself. Proxy headers
can't be relied on either: a TCP tunnel adds none. The key doesn't depend on
any of that, and the address and header checks stay as a second layer.

## 2. The scale's Wi-Fi network is firewalled (Wi-Fi Bridge)

Devices on the bridge's network (`10.240.0.0/24`) may use DHCP (UDP 67), DNS
(port 53 on `10.240.0.1`) and the relay (TCP 80 on `10.240.0.1`), nothing
else. Nothing is routed from or to that network. Other interfaces can't reach
`10.240.0.0/24`: Linux otherwise answers for `10.240.0.1` on any interface, so
a LAN machine with a route could reach the relay.

The rules are in one nftables table of the app's own, `inet aria_bridge`.
nftables tables are independent, so Home Assistant's and Docker's rules are
neither changed nor bypassed, and stopping the app deletes only that table.
Where nftables isn't available, the app uses iptables chains of its own
(`ARIA_BRIDGE_IN`, `ARIA_BRIDGE_FWD`), each with one jump from `INPUT` and
`FORWARD`, and removes them on stop. If neither works, the app fails closed:
it keeps the scale's network off, logs why, retries every minute, and Home
Assistant shows a repair notice. The scale can't send weigh-ins until it's
fixed.

`tools/firewall-netns-test.sh` checks all of this in network namespaces
(needs root).

## 3. Only your scale may use it (Wi-Fi Bridge, second layer)

The bridge remembers the scale's MAC address. It admits only that address to
the Wi-Fi (hostapd's MAC filter) and to the relay; other devices get a 404,
even with the Wi-Fi password.

- **Upgrading:** no scale is known yet, so the first device to send a valid
  weigh-in is remembered. That is your scale, the only device with the Wi-Fi
  password. Nothing needs to be paired again.
- **A new or replacement scale:** **Configure → Pair a scale**. For an hour
  afterwards, the next new scale to send a weigh-in is added. Remove the old
  one under **Configure → Allowed scales**.
- MAC addresses can be copied, so this only backs up the WPA2 password.

## Upgrading

Update the **apps first, then the integration**:

1. **Settings → Apps → Aria Reborn Wi-Fi Bridge** (or Redirect Proxy) →
   **Update**. The new app still works with the old integration: it falls back
   to `/scale/` until it has a key.
2. **Settings → Marketplace → Aria Reborn → Update**, then restart Home
   Assistant. The integration hands the key to the bridge within seconds.

If the integration is updated first, weigh-ins are refused until the app is
updated, and a repair notice says which app to update. The scale keeps
readings it couldn't send and sends them with the next successful upload. That
is the scale's usual behaviour, but it hasn't been tested for this case, so
updating in the order above is safer.

If you run your own reverse proxy instead of the apps, see **Configure →
Other reverse proxies** for the path and an nginx example. If Home Assistant
runs in Docker without host networking, a proxy on the same computer reaches
it from the Docker network's gateway (often `172.17.0.1`). Add that address
there. Home Assistant's log names the refused address.

## Rolling back

Nothing needs hand editing to go back, and the scale doesn't need pairing
again.

- **Integration only:** in the Marketplace, open **Aria Reborn**, choose
  **⋮ → Redownload** (or **Download**), pick version 0.3.0, then restart Home
  Assistant. The 0.4.0 apps notice
  that Home Assistant no longer knows the relay path and fall back to
  `/scale/` by themselves.
- **Apps as well:** roll back the integration first (above). Then restore the
  apps from the backup Home Assistant offers to make when updating:
  **Settings → System → Backups**, choose it, **Restore** → the app only.
  Or reinstall the earlier version from the repository's
  [releases](https://github.com/domesticatedviking/hass-aria-reborn/releases).
  If you roll back only an app and not the integration, weigh-ins are refused:
  the old app doesn't know the relay path.
- The firewall goes when the app stops. If the app was killed and then
  uninstalled, a reboot clears its rules; nothing is saved to disk.
- After rolling back, the old public routes answer again from wherever Home
  Assistant can be reached, as before 0.4.0.

## Checking it on your system

**A real weigh-in:** step on the scale. The Wi-Fi Bridge's log (**Settings →
Apps → Aria Reborn Wi-Fi Bridge → Log**) should show:

```
Received the relay key from Home Assistant
Scale 10.240.0.23: "POST /scale/upload HTTP/1.1" 200 -
Scale 20:f8:… is now allowed on the network; other devices are turned away
```

(The last line only after the first weigh-in since the update.) The person's
weight updates in Home Assistant. **Configure → Allowed scales** lists the scale
and shows the firewall as on.

**404 from the LAN:** from another computer at home, replacing the address
with Home Assistant's:

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://192.168.1.50:8123/scale/upload
```

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://192.168.1.50:8123/scale/validate
```

Both should print `404` (0.3.0 printed `400` and `200`).

**404 from outside:** from a phone on mobile data, or any machine outside your
home, with your public address:

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://ha.example.com/scale/upload
```

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://ha.example.com/scale/validate
```

Both should print `404`.

**The relay path isn't usable from outside either:** copy the path from
**Configure → Other reverse proxies** and try it from outside the same way:

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://ha.example.com/api/aria_reborn/relay/PASTE-KEY/scale/validate
```

It should print `404`, and Home Assistant's log shows `Refused a scale request
with the relay key from … (through a proxy or tunnel)`. Because the key has
now been used outside, make a new one afterwards. To do that, remove the Aria
Reborn integration and add it again; profiles have to be re-entered, so you may
prefer to skip this check.

## Known limits

- Anyone who can run code on the Home Assistant machine, or who is a Home
  Assistant administrator, can read the key. They could already do much more.
- The bridge's API on `127.0.0.1:8732` has no password, as before. Only
  programs on the machine itself can reach it. It shows the scale's Wi-Fi
  password to them, as the integration does to administrators.
- With the **Redirect Proxy** (option B), the proxy is reachable from your LAN
  on port 80 by design: the scale is on the LAN. A device on your LAN can
  send fake weigh-ins through it. Never forward port 80 to it from the
  internet. Option A avoids this.
- The Wi-Fi password and MAC filter stop casual access to the scale's network.
  Someone nearby who records the scale's MAC address and cracks or learns the
  WPA2 password could still pose as the scale.

## Reporting a problem

For anything that could help an attacker, use **Report a vulnerability** under
the repository's **Security** tab on GitHub if it's offered. Otherwise open an
issue at <https://github.com/domesticatedviking/hass-aria-reborn/issues>
asking for a private contact, without the details.

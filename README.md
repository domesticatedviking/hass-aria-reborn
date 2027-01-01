# Aria Reborn

A Home Assistant integration that keeps the **1st generation Fitbit Aria**
Wi-Fi scale working without Fitbit's servers. Weigh-ins go straight to Home
Assistant and stay on your network.

The scale sends its data over plain HTTP to `www.fitbit.com`. Aria Reborn
answers in Fitbit's place: point that hostname at Home Assistant and the scale
uploads to you instead.

**Version 0.4.0.** The integration and both apps always share the same
version number; see the [changelog](CHANGELOG.md).

## Features

- Scales are found automatically on their first upload
- **Multiple people:** add a user profile for each person. The scale works out
  who stepped on it, and each person's weight, body fat, BMI and last weigh-in
  are grouped under a device with their name.
- Scale sensors for the latest weigh-in (whoever it was) and battery, plus
  impedance as a disabled diagnostic sensor
- An `aria_reborn_measurement` event for every weigh-in, including ones the
  scale stored while it was offline
- Lets you choose the units the scale displays (kg, lb or stone)
- **Erase weigh-ins:** start fresh for one person, everyone or the scale,
  keeping profiles and pairing
- **Aria Reborn Wi-Fi Bridge** app: a private Wi-Fi network just for the scale, with
  one-click pairing from Home Assistant, and no router or DNS changes
- A laptop script to change the scale's Wi-Fi network without the app
  ([see below](#changing-the-scales-wi-fi-network))
- **Locked down:** Home Assistant accepts the scale's data only from its
  relay, never from the LAN or the internet, and the bridge's Wi-Fi is
  firewalled and admits only your scale ([security](#security))

## Dashboard cards

Ready-to-paste cards for weight, body fat and BMI graphs are in
[`dashboards/`](dashboards/README.md).

[![Example dashboard](dashboards/example.png)](dashboards/README.md)

## How it works without Fitbit's servers

The scale doesn't need Fitbit's servers to be smart. It needs something at
`www.fitbit.com` that speaks its protocol:

1. After each weigh-in, the scale sends a small binary upload to
   `http://www.fitbit.com/scale/upload`. It uses plain HTTP with no
   certificate check, so it trusts whatever answers at that name.
2. Either the Aria Reborn Wi-Fi Bridge app's private network, or a DNS override on your
   home network, sends that name to Home Assistant.
3. Aria Reborn decodes the upload (weight, impedance, body fat, battery,
   timestamps) and replies the way Fitbit did: the current time, the display
   units and the list of user profiles. The scale uses those profiles to tell
   people apart and to calculate body fat itself.
4. Changing Wi-Fi settings never involved Fitbit's servers either. The
   scale's setup-mode access point takes them directly (see
   [below](#changing-the-scales-wi-fi-network)).

## Installation

Needs Home Assistant 2026.11 or later for the steps below. (On older versions,
add the repository as a custom repository in HACS instead.)

### Marketplace

1. Go to **Settings → Marketplace** and choose **Add from link**.
2. Enter `https://github.com/domesticatedviking/hass-aria-reborn` and select
   **Add**. If asked for the type, choose **Integration**. Adding a custom
   repository asks you to connect GitHub the first time.
3. Install **Aria Reborn** and restart Home Assistant.
4. Go to **Settings → Devices & services → Add integration → Aria Reborn**.

### Manual

Copy `custom_components/aria_reborn` into your Home Assistant `config/custom_components/`
folder, restart, then add the integration as above.

## Network setup

The scale always sends its data to `http://www.fitbit.com` on port 80, and
its firmware has no setting to change that, so that traffic must be redirected
to Home Assistant. There are two ways.

### Option A: Aria Reborn Wi-Fi Bridge (recommended for Home Assistant OS with Wi-Fi)

If Home Assistant runs on hardware with Wi-Fi (such as a Raspberry Pi) and is
connected by Ethernet, the **Aria Reborn Wi-Fi Bridge** app (apps were called
add-ons before Home Assistant 2026.2) uses the otherwise idle Wi-Fi adapter to
run a private network just for the scale. If Home Assistant connects over
Wi-Fi, a USB Wi-Fi adapter does the same job. It needs no router or DNS
changes, it pairs the scale from Home Assistant, and the scale never reaches
the internet.

1. Add this repository to the app store:

   [![Add repository to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fdomesticatedviking%2Fhass-aria-reborn)

   Or open **Apps**, go to its store, choose **⋮ → Repositories** and add
   `https://github.com/domesticatedviking/hass-aria-reborn`. Then choose
   **⋮ → Check for updates**; the apps appear near the bottom of the store.
2. Install **Aria Reborn Wi-Fi Bridge** and follow its **Documentation**
   tab: set your country and start it.
3. Pair the scale: **Settings → Devices & services → Aria Reborn →
   Configure → Pair a scale**.

The app picks a free Wi-Fi adapter automatically, preferring a USB one, and
never takes the adapter Home Assistant connects through. A USB adapter also
helps for better range, and a second adapter keeps the scale's network up
during pairing. To choose the adapters yourself, use **Configure → Wi-Fi
adapters** in the integration.

### Option B: redirect `www.fitbit.com` on your network

Use this if Home Assistant has no spare Wi-Fi adapter, or doesn't run Home
Assistant OS. You need two things:

1. **A redirect for `www.fitbit.com`.** You don't need a new DNS server, just
   one override wherever the scale gets its DNS. Pick the first option that
   works for you:
   - **Your router's local DNS or static host entries** (OpenWrt,
     pfSense/OPNsense, UniFi, MikroTik, ASUS Merlin and many others). If
     possible, limit it to the scale's IP address so your other devices still
     reach the real fitbit.com.
   - **The AdGuard Home or Pi-hole app in Home Assistant**, if your router
     can't do it. Add a DNS rewrite there, then point your router's DNS at
     Home Assistant's IP address: the DHCP DNS setting, or on routers without
     one (such as Netgear) the Internet/WAN DNS setting. Be aware that every
     device in your home then depends on Home Assistant for DNS: whenever it
     restarts or stalls, web pages stop loading for a minute or two. Option A
     avoids this.
   - **No DNS at all:** if your router supports destination NAT, redirect
     the scale's outgoing port-80 traffic to your proxy.
2. **Something listening on port 80** that forwards `/scale/` to Home
   Assistant, which normally listens on port 8123.

   **Home Assistant OS:** install the **Aria Reborn Redirect Proxy** app from this
   repository (add the repository as in option A).

   **Other installs:** run any reverse proxy on port 80. Home Assistant
   accepts the scale's requests only on a secret relay path. Find it, with a
   ready-made nginx block, under **Settings → Devices & services → Aria
   Reborn → Configure → Other reverse proxies**. In nginx:

```nginx
server {
    listen 80;
    server_name www.fitbit.com;

    # From Configure → Other reverse proxies
    location ~ ^/scale/(upload|register|validate)$ {
        rewrite ^ /api/aria_reborn/relay/YOUR-KEY$uri break;
        proxy_pass http://homeassistant.local:8123;
    }
}
```

Don't add `X-Forwarded-For` or similar headers: the integration refuses
requests that carry them. If the proxy runs on another machine, add its
address on the same page. Never expose this proxy to the internet.

To check it works, run this from any machine that uses the overridden DNS:

```bash
curl http://www.fitbit.com/scale/validate
```

It should print `T`. Then step on the scale; a new **Aria XXXXXX** device
should appear in Home Assistant.

## User profiles

Without profiles, every weigh-in is a "guest" weigh-in: you get weight but not
body fat, under the scale's device.

To set up profiles, go to **Settings → Devices & services → Fitbit Aria
Reborn** and choose **Add user profile** for each person. You'll enter:

- **Name**: their sensors are grouped under a device with this name, for
  example `sensor.erik_weight`, `sensor.erik_body_fat`, `sensor.erik_bmi`.
- **Name on the scale** (optional): what the scale's display shows.
- **Date of birth, sex and height**: the scale uses these to estimate body fat.
- **Current weight**: roughly what they weigh now.

Profiles are sent to the scale on its next upload. If you don't want to wait,
step on the scale once; the first weigh-in after adding a profile may still
count as a guest.

**How the scale tells people apart:** it uses weight. A weigh-in within
4 kg (about 9 lb) of a person's last weigh-in is credited to them, and
Aria Reborn moves that window as their weight changes. Two people whose
weights are within a few kilograms of each other may be mixed up, and a
weigh-in that fits nobody is recorded as a guest. If the scale stops
recognizing someone (after a big weight change, for example), edit their
profile (⋮ → **Reconfigure**) and enter their current weight.

Each weigh-in also fires an `aria_reborn_measurement` event with the person's
name (`user`, or `null` for guests), so you can build automations or log guest
weigh-ins yourself.

### Erasing weigh-ins

To start fresh, go to **Settings → Devices & services → Aria Reborn**,
select the gear icon next to **Fitbit Aria**, and choose **Erase weigh-ins**.
Pick the people (and optionally the scale's own sensors), turn on the
confirmation switch and select **Submit**.

This permanently deletes their history, graph data and current values from
Home Assistant. Profiles, settings and the scale's Wi-Fi pairing are kept, and
new weigh-ins are recorded as usual. The scale goes back to expecting each
erased person at the weight in their profile, so check that it's current.

## Changing the scale's Wi-Fi network

With the **Aria Reborn Wi-Fi Bridge** app, use **Configure → Pair a scale** in the
integration; it can also put the scale on any other Wi-Fi network. Without
it, use the laptop script below.

The scale only accepts Wi-Fi settings through its own temporary access point,
which it opens in setup mode. Without the Wi-Fi Bridge app, Home Assistant can't reach
that network, so this repo includes a small script to run from a laptop:
[`tools/aria_wifi_setup.py`](tools/aria_wifi_setup.py). It needs only Python 3.

1. **Set up the network redirect first** (above). When the scale joins the new
   network it checks in with "fitbit.com" right away, and setup fails if
   nothing answers.
2. **Put the scale in setup mode:** take out one battery, wait 10 seconds, and
   put it back. The display shows `HI :)`, a version number, then
   `SETUP ACTIVE`. If the scale already had a network, step on it to make it
   forget the old one.
3. **Join the scale's network:** on your laptop, connect to the open Wi-Fi
   network named `Aria XXXXXX`.
4. **Send the new settings:**

   ```bash
   python3 tools/aria_wifi_setup.py
   ```

   Enter the network name and password when asked. Run with `--help` for all
   options, or `--dry-run` to see the request without sending it.

5. Reconnect your laptop to your normal network. The scale should join the new
   network and appear in Home Assistant.

The scale supports **2.4 GHz** networks using **WPA/WPA2-Personal** (or open
networks) only. If your router uses WPA3 only or 5 GHz only, enable a 2.4 GHz
WPA2 or WPA2/WPA3 mixed-mode network.

Without the script, this `curl` command does the same thing:

```bash
curl 'http://192.168.240.1/scale/setup?ssid=YourNetwork&custom_password=YourPassword' -H 'Cookie: token=AAAAAA-AAAAAAAAA'
```

## Security

Anyone who could reach Home Assistant could once post weigh-ins or register
made-up scales. From 0.4.0:

- `/scale/*` on Home Assistant answers 404 to everyone. The scale's requests
  are accepted only through its relay, on a secret path, from this machine,
  and without proxy or tunnel headers. That rules out the LAN, a port
  forward, Home Assistant Cloud and Cloudflare, Tailscale or NGINX tunnels.
- The Wi-Fi Bridge firewalls the scale's network (DHCP, DNS and the relay
  only) and admits only your scale's MAC address.

**Update the apps first, then the integration.** [SECURITY.md](SECURITY.md)
explains how it works and how to roll back. It also shows how to check that
`/scale/*` returns 404 from your LAN and from outside.

## Limitations and roadmap

- Guest weigh-ins can't be assigned to a person after the fact yet.
- The 4 kg matching window is fixed; it could become a setting.
- Firmware updates are always reported as "none available".
- Not yet tested against every Aria firmware version. If yours behaves
  differently, please open an issue with debug logs
  (`logger: logs: custom_components.aria_reborn: debug`).

## Development

```bash
uv venv -p 3.13
```

```bash
uv pip install pytest-homeassistant-custom-component ruff
```

```bash
uv run --no-project pytest
```

## Credits

The Aria protocol was reverse-engineered by the community. The
[helvetic](https://github.com/micolous/helvetic) project's protocol notes were
the main reference for this integration. Aria Reborn is not affiliated with
Fitbit or Google.

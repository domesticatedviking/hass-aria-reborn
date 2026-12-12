# Fitbit Aria Reborn

A Home Assistant integration that keeps the **1st generation Fitbit Aria**
Wi-Fi scale working without Fitbit's servers. Weigh-ins go straight to Home
Assistant and stay on your network.

The scale sends its data over plain HTTP to `www.fitbit.com`. Aria Reborn
answers in Fitbit's place: point that hostname at Home Assistant and the scale
uploads to you instead.

## Features

- Scales are found automatically on their first upload
- Sensors for weight, body fat, last measurement time and battery, plus
  impedance as a disabled diagnostic sensor
- An `aria_reborn_measurement` event for every weigh-in, including ones the
  scale stored while it was offline
- Lets you choose the units the scale displays (kg, lb or stone)
- A helper script to change the scale's Wi-Fi network and password
  ([see below](#changing-the-scales-wi-fi-network))

## Installation

### HACS

1. In HACS, open the menu → **Custom repositories**, and add
   `https://github.com/domesticatedviking/hass-aria-reborn` as an **Integration**.
2. Install **Fitbit Aria Reborn** and restart Home Assistant.
3. Go to **Settings → Devices & services → Add integration → Fitbit Aria Reborn**.

### Manual

Copy `custom_components/aria_reborn` into your Home Assistant `config/custom_components/`
folder, restart, then add the integration as above.

## Network setup

The scale always connects to `http://www.fitbit.com/scale/...` on **port 80**.
You need two things:

1. **A DNS override** so `www.fitbit.com` resolves to a machine on your
   network. Pi-hole, AdGuard Home, dnsmasq, OpenWrt and most router firmware
   can do this. Ideally apply it only to the scale's IP address so other
   devices can still reach the real fitbit.com.
2. **Something listening on port 80** that forwards `/scale/` to Home
   Assistant, which normally listens on port 8123.

Example nginx config:

```nginx
server {
    listen 80;
    server_name www.fitbit.com;

    location /scale/ {
        proxy_pass http://homeassistant.local:8123;
        proxy_http_version 1.1;
    }
}
```

Don't add `X-Forwarded-For` headers unless you have configured Home Assistant's
`http: use_x_forwarded_for` and `trusted_proxies` options. Otherwise Home
Assistant rejects the request.

To check it works, run this from any machine that uses the overridden DNS:

```bash
curl http://www.fitbit.com/scale/validate
```

It should print `T`. Then step on the scale; a new **Aria XXXXXX** device
should appear in Home Assistant.

## Changing the scale's Wi-Fi network

The scale only accepts Wi-Fi settings through its own temporary access point,
which it opens in setup mode. Home Assistant usually can't reach that network,
so this repo includes a small script to run from a laptop:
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

## Limitations and roadmap

- **User profiles are not yet supported.** The scale treats everyone as a
  guest, so it reports weight but not body fat. The protocol code can already
  send user profiles; adding a way to set them up in Home Assistant is the next
  step.
- Multiple people using one scale isn't supported yet (it depends on user
  profiles).
- Firmware updates are always reported as "none available".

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

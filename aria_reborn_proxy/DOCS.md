# Aria Reborn Redirect Proxy

The Fitbit Aria scale always sends its uploads to `http://www.fitbit.com` on
port 80. Home Assistant listens on port 8123, so this app listens on port
80 and forwards the scale's requests (`/scale/upload`, `/scale/register` and
`/scale/validate`) to Home Assistant. Other paths get a 404.

For security, Home Assistant only accepts the scale's requests on a secret
relay path. The app reads it from the Aria Reborn integration through the
Supervisor, which is why it asks for access to the Home Assistant API. Nothing
needs to be set up. Before the integration is updated to 0.4.0, the app uses
the old `/scale/` routes.

This app is reachable from your whole LAN on port 80, because the scale is on
your LAN. **Never forward port 80 to it from the internet.** The Wi-Fi Bridge
app (option A) keeps the scale on a network of its own instead.

You also need a DNS redirect so `www.fitbit.com` points at your Home Assistant
machine. See the
[setup guide](https://github.com/domesticatedviking/hass-aria-reborn#network-setup).

## Options

### `home_assistant_url`

Where to forward requests. The default, `http://homeassistant:8123`, works
for most installs. If you set up HTTPS directly in Home Assistant (for example
with the DuckDNS or Let's Encrypt app and `ssl_certificate` in your
configuration), change it to `https://homeassistant:8123`.

## Checking it works

From a computer on your network, run:

```
curl http://www.fitbit.com/scale/validate
```

It should print `T`. The app's log shows each request the scale makes.

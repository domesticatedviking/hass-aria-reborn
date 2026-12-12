# Aria Reborn Redirect Proxy

The Fitbit Aria scale always sends its uploads to `http://www.fitbit.com` on
port 80. Home Assistant listens on port 8123, so this app listens on port
80 and forwards the scale's `/scale/` requests to Home Assistant. Other paths
get a 404.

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

# Aria Reborn Wi-Fi Bridge

Aria Reborn Wi-Fi Bridge gives your Fitbit Aria scale its own private Wi-Fi network,
run by Home Assistant's Wi-Fi adapter. On that network, `www.fitbit.com`
leads to Home Assistant, so the scale works with no changes to your router or
home DNS. The scale can't reach the internet from it.

It also pairs scales: from Home Assistant you can tell a scale in setup mode
which network to join, with no laptop needed.

## What you need

- Home Assistant OS on hardware with Wi-Fi (a Raspberry Pi 3, 4 or 5 is
  ideal), **connected to your network by Ethernet**, or a USB Wi-Fi adapter
  that supports access-point mode (MediaTek MT7610U, MT7612U and RT5370 work
  well; many Realtek adapters don't).
- The **Aria Reborn** integration, installed and set up.
- Don't run this together with the **Aria Reborn Redirect Proxy** app: both use
  port 80. This app replaces it.

## Setup

1. **Free up the Wi-Fi adapter.** Go to **Settings → System → Network**. If
   Wi-Fi (wlan0) is listed with a connection, turn it off; Home Assistant must
   be using Ethernet. The app refuses to start if Home Assistant still uses
   the adapter, so you can't cut Home Assistant off by mistake.
2. **Set your country** in the app's **Configuration** tab (for example
   `US`, `GB`, `DE`). This sets the legal Wi-Fi channels and power.
3. **Start the app** and check the **Log** tab for
   `Wi-Fi network 'AriaBridge' is up`.
4. **Check the network exists:** your phone should list a Wi-Fi network
   called **AriaBridge**. You don't need to join it.
5. **Pair the scale:** go to **Settings → Devices & services → Fitbit Aria
   Reborn → Configure → Pair a scale**, choose **Aria Reborn Wi-Fi Bridge network** and
   follow the steps. You'll put the scale in setup mode (battery out for 10
   seconds), and Home Assistant does the rest.

Until step 5, the scale keeps working on whatever network it was using.

## Options

| Option | Default | Notes |
| --- | --- | --- |
| Network name | `AriaBridge` | Only the scale uses it. |
| Network password | generated | Leave empty to use a generated password; pairing sends it to the scale for you. |
| Country code | `US` | Two letters. |
| Channel | `6` | 2.4 GHz, 1–13. |
| Wi-Fi adapter | `wlan0` | The Pi's built-in Wi-Fi. USB adapters are usually `wlan1`. |
| Second Wi-Fi adapter for pairing | empty | With a second adapter, the network stays up while pairing. |
| WPA compatibility mode | off | Also allows older WPA encryption. Turn on only if the scale can't join. |
| Home Assistant address | `http://127.0.0.1:8123` | Change to `https://127.0.0.1:8123` if Home Assistant itself uses HTTPS. |

## Recovering a scale

Pairing never touches the scale's firmware, and a failed attempt can always be
retried: take a battery out for 10 seconds, put it back, and pair again. You
can also put the scale back on your home Wi-Fi at any time, by choosing
**Another Wi-Fi network** in the pairing dialog, or with the laptop script in
the repository's `tools` folder.

## Troubleshooting

- **"wlan0 is in use as a network connection"**: Home Assistant is using
  the adapter. Turn its Wi-Fi off (step 1), or use a USB adapter.
- **"Wi-Fi interface … was not found"**: check the adapter name. On a Pi
  the built-in Wi-Fi is `wlan0`.
- **"hostapd or dnsmasq exited"**: read the lines above it in the log. An
  "address in use" error means another app (often AdGuard Home or Pi-hole)
  is using port 53 on all addresses.
- **The scale can't join**: turn on WPA compatibility mode, restart the app
  and pair again. Keep the scale within range of the Pi.
- **The scale joined but no weigh-ins appear**: the log shows each request
  from the scale. If there are none, check that the integration is set up. If
  requests appear with errors, check the Home Assistant address option.

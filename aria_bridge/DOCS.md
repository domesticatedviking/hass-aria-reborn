# Aria Reborn Wi-Fi Bridge

Aria Reborn Wi-Fi Bridge gives your Fitbit Aria scale its own private Wi-Fi network,
run by Home Assistant's Wi-Fi adapter. On that network, `www.fitbit.com`
leads to Home Assistant, so the scale works with no changes to your router or
home DNS. The scale can't reach the internet from it.

It also pairs scales: from Home Assistant you can tell a scale in setup mode
which network to join, with no laptop needed.

## What you need

- Home Assistant OS, and a Wi-Fi adapter that Home Assistant isn't using for
  its own connection. Either:
  - the built-in Wi-Fi (a Raspberry Pi 3, 4 or 5 is ideal), with Home
    Assistant **connected to your network by Ethernet**, or
  - a USB Wi-Fi adapter that supports access-point mode, if Home Assistant
    connects over Wi-Fi or you want better range. MediaTek MT7610U, MT7612U
    and RT5370 adapters work well; many Realtek adapters don't.
- The **Aria Reborn** integration, installed and set up.
- Don't run this together with the **Aria Reborn Redirect Proxy** app: both use
  port 80. This app replaces it.

## Setup

1. **Have a free Wi-Fi adapter.** If Home Assistant is on Ethernet and you
   don't use its Wi-Fi, turn the Wi-Fi off under **Settings → System →
   Network**. If Home Assistant connects over Wi-Fi, plug in a USB Wi-Fi
   adapter instead (see [Home Assistant already uses its Wi-Fi](#home-assistant-already-uses-its-wi-fi)).
   The app never takes an adapter Home Assistant is connected through, so you
   can't cut Home Assistant off by mistake.
2. **Set your country** in the app's **Configuration** tab (for example
   `US`, `GB`, `DE`). This sets the legal Wi-Fi channels and power.
3. **Start the app** and check the **Log** tab. It lists the Wi-Fi adapters
   it found, which one it picked, and then `Wi-Fi network 'AriaBridge' is up`.
4. **Check the network exists:** your phone should list a Wi-Fi network
   called **AriaBridge**. You don't need to join it.
5. **Pair the scale:** go to **Settings → Devices & services → Fitbit Aria
   Reborn → Configure → Pair a scale**, choose **Aria Reborn Wi-Fi Bridge network** and
   follow the steps. You'll put the scale in setup mode (battery out for 10
   seconds), and Home Assistant does the rest.

Until step 5, the scale keeps working on whatever network it was using.

## Choosing the Wi-Fi adapter

By default the app picks an adapter automatically:

- It only considers adapters that can run a Wi-Fi network (access-point
  mode on 2.4 GHz) and that Home Assistant isn't using. It also skips
  adapters with Wi-Fi set up under **Settings → System → Network**, even if
  they aren't connected right now. You can still choose one of those
  yourself.
- It prefers a USB adapter over the built-in one.
- If a second free adapter exists, it's used for pairing, so the scale's
  network stays up while pairing.
- It remembers the adapters it picked by their MAC address, so it keeps
  using the same USB adapter even if a restart or another USB port gives it
  a different name (wlan1, wlan2).
- If an adapter is unplugged, it picks again within about 10 seconds. A newly
  plugged-in adapter is only picked up when there's no network running, so
  the network doesn't jump between adapters.

To choose for yourself, go to **Settings → Devices & services → Aria Reborn →
Configure → Wi-Fi adapters**. The dropdowns list only adapters the app can
use, and the dialog says why any others can't be used. Your choice takes
priority over the app's options and is kept across restarts; the app
restarts its network on the new adapter straight away.

You can also set the adapter in the app's **Configuration** tab, by name or
by MAC address. That's used when the choice in Home Assistant is
**Automatic** or the app's setting.

### Home Assistant already uses its Wi-Fi

If Home Assistant connects to your network over Wi-Fi, keep it that way:

1. Plug a USB Wi-Fi adapter that supports access-point mode into the Pi (see
   [What you need](#what-you-need)).
2. Start (or restart) the app. With the adapter option on `auto`, it uses the
   USB adapter and leaves the built-in Wi-Fi to Home Assistant. The log
   shows something like:

   ```
   Wi-Fi adapter wlan0: built-in, Broadcom (dc:a6:32:…): is in use by Home Assistant (address 192.168.1.50/24)
   Wi-Fi adapter wlan1: USB, MediaTek Inc. Wireless (00:c0:ca:…): free
   Running the scale's network on wlan1: USB, MediaTek Inc. Wireless (chosen automatically)
   ```

3. Continue with step 2 of [Setup](#setup).

With only that one USB adapter, pairing uses it too; most adapters can keep
the scale's network up while pairing. A second USB adapter guarantees it.

## Options

| Option | Default | Notes |
| --- | --- | --- |
| Network name | `AriaBridge` | Only the scale uses it. |
| Network password | generated | Leave empty to use a generated password; pairing sends it to the scale for you. |
| Country code | `US` | Two letters. |
| Channel | `6` | 2.4 GHz, 1–13. |
| Wi-Fi adapter | `auto` | `auto`, or an adapter's name (`wlan0`, `wlan1`) or MAC address. A choice made in Home Assistant takes priority. |
| Second Wi-Fi adapter for pairing | empty | Empty: a second free adapter if there is one. `none`: always the network's adapter. Or a name or MAC address. |
| WPA compatibility mode | off | Also allows older WPA encryption. Turn on only if the scale can't join. |
| Home Assistant address | `http://127.0.0.1:8123` | Change to `https://127.0.0.1:8123` if Home Assistant itself uses HTTPS. |

## Security

The scale's network is for the scale alone:

- **Firewall:** devices on it get an address (DHCP), name lookups (DNS) and
  the scale relay, nothing else. They can't reach Home Assistant, other apps
  or your home network, and nothing is routed in or out. The rules are in the
  app's own nftables table (`inet aria_bridge`), or its own iptables chains
  where nftables isn't available. Home Assistant's and Docker's rules aren't
  touched, and stopping the app removes the app's rules.
- **Only your scale:** the app remembers your scale's MAC address after its
  first weigh-in and turns other devices away, at the Wi-Fi and at the relay,
  even if they have the password. After pairing a scale to this network, the
  next new scale that weighs in within an hour is added. See and remove scales
  under **Configure → Allowed scales** in the integration.
- **Relay key:** the app passes the scale's requests to Home Assistant on a
  secret path that the Aria Reborn integration gives it automatically. Home
  Assistant refuses the scale's requests from anywhere else: the LAN, the
  internet or a tunnel.

See [SECURITY.md](https://github.com/domesticatedviking/hass-aria-reborn/blob/main/SECURITY.md)
for details, upgrading and rolling back.

## Recovering a scale

Pairing never touches the scale's firmware, and a failed attempt can always be
retried: take a battery out for 10 seconds, put it back, and pair again. You
can also put the scale back on your home Wi-Fi at any time, by choosing
**Another Wi-Fi network** in the pairing dialog, or with the laptop script in
the repository's `tools` folder.

## Troubleshooting

- **"No Wi-Fi adapter is free to run the scale's network"**: every adapter
  is either used by Home Assistant or can't run a network; the message lists
  each one and why. Plug in a suitable USB adapter, or connect Home Assistant
  by Ethernet and turn off its Wi-Fi. The app keeps running and picks up a
  new adapter within about 10 seconds.
- **"wlan0 is in use by Home Assistant"** after you entered `wlan0` in the
  app's options: Home Assistant connects through that adapter. Set the option
  back to `auto`, or choose another adapter.
- **"Wi-Fi adapter … was not found"**: check the name in the app's options,
  or set it to `auto`. The log lists the adapters the app found.
- **"can't run a Wi-Fi network (no access-point mode on 2.4 GHz)"**: that
  adapter's driver doesn't support running a network. Use another adapter.
- **"hostapd or dnsmasq exited"**: read the lines above it in the log. An
  "address in use" error means another app (often AdGuard Home or Pi-hole)
  is using port 53 on all addresses.
- **The scale can't join**: turn on WPA compatibility mode, restart the app
  and pair again. Keep the scale within range of the Pi.
- **The scale joined but no weigh-ins appear**: the log shows each request
  from the scale. If there are none, check that the integration is set up. If
  requests appear with errors, check the Home Assistant address option.
- **"Turned away … not an allowed scale"**: a device other than your scale
  sent a request. If it's a new scale, pair it from Home Assistant, or use
  **Configure → Allowed scales → Let the next new scale in**.
- **"No relay key from the Aria Reborn integration yet"**: update the
  integration to 0.4.0 or later and restart Home Assistant. Until then the app
  uses the old public routes, so weigh-ins keep working.
- **"Could not set up the firewall"**: the app keeps the scale's network off
  rather than run it unprotected, so weigh-ins stop, and Home Assistant shows
  a repair notice. It retries every minute. Restart the app; if it persists,
  open an issue with the log.

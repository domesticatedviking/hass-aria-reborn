# Changelog

From 0.4.0, the integration and both apps share one version number.

## Unreleased

- Fails closed: if the firewall can't be set up with nftables or iptables, the
  scale's Wi-Fi network stays off (it used to start without restrictions).
  The reason is logged once, the firewall is retried every minute, and the
  integration shows an error repair.

## 0.4.0

Security hardening. Updating keeps the scale paired and needs no settings
changes; update this app before the integration.

- The scale's requests go to Home Assistant on a secret relay path that the
  Aria Reborn integration gives the app. Until it does (integration older than
  0.4.0), the app uses `/scale/` as before.
- Only the scale's requests are relayed (`/scale/upload`, `/scale/register`,
  `/scale/validate`), and no headers from the client are passed on. Requests
  from outside the scale's network get a 404.
- Firewall for the scale's network: DHCP, DNS and the relay only, no routing,
  no access from other interfaces. In the app's own nftables table (or
  iptables chains); removed on stop.
- The scale's MAC address is remembered on its first weigh-in; other devices
  are turned away at the Wi-Fi and at the relay. Pairing a scale to this
  network lets the next new scale in for an hour.

## 0.2.0

- The Wi-Fi adapter is now picked automatically by default: a free adapter
  that can run a network, preferring USB, never one Home Assistant uses for
  its own connection. A second free adapter is used for pairing.
- Choose the adapters from Home Assistant: **Aria Reborn → Configure → Wi-Fi
  adapters** lists the usable ones and says why others can't be used.
- Picks are remembered by MAC address, so a USB adapter that comes back with
  another name is still used. The adapter option also accepts a MAC address.
- Unplugging the adapter moves the network to another free one. With no
  usable adapter, the app keeps running and says why, instead of stopping.
- If you had set the Wi-Fi adapter option, that setting is kept. Set it to
  `auto` to use automatic selection.

## 0.1.2

- Renamed to Aria Reborn Wi-Fi Bridge, with a matching icon. Settings,
  pairing and the network name are unchanged.

## 0.1.1

- Fix: pairing reported success when the scale had refused the settings. The
  scale's reply is now checked, and its error message is shown.
- With only the built-in Wi-Fi, the bridge network now stays on while pairing
  (using a second, virtual interface on the same chip), so the scale can see
  it. The network moves to the scale's channel if needed.
- Retry while the scale is still scanning for networks.
- Log what the scale's setup page offers, to help diagnose pairing problems.

## 0.1.0

- First release: a private Wi-Fi network for the scale, DNS and DHCP for it,
  forwarding to Home Assistant, and pairing on request from the integration.

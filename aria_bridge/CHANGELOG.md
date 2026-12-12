# Changelog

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

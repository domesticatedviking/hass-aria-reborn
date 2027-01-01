# Changelog

From 0.4.0, the integration and both apps share one version number.

## 0.4.0

- Forwards the scale's requests to Home Assistant on the Aria Reborn
  integration's secret relay path, read through the Supervisor (the app now
  asks for Home Assistant API access). Before the integration is updated, it
  uses `/scale/` as before.
- Only `/scale/upload`, `/scale/register` and `/scale/validate` are passed on,
  with bodies up to 64 KB.

## 0.1.1

- Renamed to Aria Reborn Redirect Proxy, with a matching icon. Nothing else
  changed.

## 0.1.0

- First release: forwards the Aria scale's port-80 traffic to Home Assistant.

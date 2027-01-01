# Changelog

The Aria Reborn integration and both apps (Wi-Fi Bridge and Redirect Proxy)
share one version number from 0.4.0. Each release bumps all of them together.
The apps' own changelogs have the app-specific details.

## Unreleased

- Wi-Fi Bridge: if neither nftables nor iptables can set up the firewall, the
  scale's network now stays off instead of running unprotected. The app logs
  why and retries every minute, and Home Assistant shows an error repair.

## 0.4.0

Security hardening. See [SECURITY.md](SECURITY.md).

**Update the apps first, then the integration.** Nothing needs editing by
hand, and the scale doesn't need pairing again.

- The public `/scale/upload`, `/scale/register` and `/scale/validate` routes
  now answer 404 to everyone. The scale's requests are accepted only on a
  secret relay path, only from this machine, the Supervisor's network for apps,
  or addresses you allow, and never with proxy or tunnel headers.
- The Wi-Fi Bridge receives the relay key from the integration automatically.
  The Redirect Proxy reads it through the Supervisor.
- Wi-Fi Bridge: firewall for the scale's network, and only the paired scale's
  MAC address is admitted.
- New **Configure → Allowed scales**: see, remove and add scales on the
  bridge's network.
- New **Configure → Other reverse proxies**: the relay path and an nginx
  example, for installs without the apps.
- Repair notices when an app needs updating or the bridge's firewall couldn't
  be set up.
- Versions: integration 0.3.0 → 0.4.0, Wi-Fi Bridge 0.2.0 → 0.4.0, Redirect
  Proxy 0.1.1 → 0.4.0.

## 0.3.0 and earlier

See the [releases](https://github.com/domesticatedviking/hass-aria-reborn/releases).

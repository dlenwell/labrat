# Changelog

What each release adds, newest first. Entries start as a draft from
`scripts/changelog.py` and are kept short.

## 0.5.7 (2026-12-09)

### Added

- **Linux machine health** (optional, read-only; contributed by Orson
  Badger, thank you): machines that only exporters read now show on the
  Cluster page as "Linux machines", drawn like Proxmox nodes with drive
  shelves and ZFS views. node_exporter adds memory, load, filesystems,
  ZFS pools, and real per-drive activity; a new smartctl_exporter
  integration reads every drive's SMART health; a new nvidia_gpu_exporter
  integration reads NVIDIA cards (temperature, fan, power, use, memory,
  and throttling). A new **Health** tab shows every machine at a glance as
  ok, warning, failing, or no data, with the reasons.

### Changed

- Cluster view styles show every choice as a segmented control instead of
  one button cycling through them.
- Fewer clicks to deep Cluster views: Summary tiles and storage bars open
  ZFS, Ceph pools, and node screens directly.
- The Discovery, Cluster, and Networks header menus list each page's tabs.
- Contributing: pull requests are reviewed and merged here on GitHub with
  a merge commit, keeping each contributor's commits under their name,
  and ship in the next release. Branch from `main` as it is; a rebase is
  only asked for when a branch contains a merge of `main`.

## 0.5.6 (2026-12-08)

### Added

- **Wall displays**: a screen can show Observations for weeks with no one
  signed in. Open `/display` on it, then enter the code it shows and a name
  in Settings → Wall displays. A paired display may load only Observations
  and the reads that page makes, renews itself on every refresh, and goes
  back to the pairing page when revoked. Pairing and revoking are audited.

### Changed

- Sign-in sessions end after 12 hours idle, and after 7 days at most,
  instead of 12 hours after signing in. Background refreshes do not count
  as activity.
- When a session ends, every page sends you to sign in, and signing in
  takes you back to the page you were on, instead of leaving it showing
  stale data.
- Higher minimum versions of SQLAlchemy, cryptography (now 51), pysnmp,
  tomlkit, and coverage; CI uses setup-node 7.2.0.

### Fixed

- On Equipment, a patch cable from a switch on a rack's top to a patch
  panel on the same rack runs straight to the panel instead of out to the
  page's right edge and back.

## 0.5.5 (2026-11-28)

### Added

- **Machine temperatures from node_exporter** (optional, read-only): CPU,
  board, and fan sensors read directly from Prometheus node_exporter, with
  no Prometheus server. Turn it on for Proxmox nodes in the Proxmox
  integration, or add a node_exporter integration with exporter URLs for
  any Linux machine; LabRat matches each one to a machine it knows. Cluster
  cards show CPU temperature, node screens and device details list every
  sensor, and a temperature past its hardware's own maximum or critical
  limit raises Running hot or Overheating on the watchlist and in the
  equipment view, one condition per sensor.
- The footer shows exactly which build is running: the release, or between
  releases a development version with its commit and pull request, linked
  to the commit.

### Changed

- Observations refreshes as soon as a source's next collection is due, and
  right away when its tab comes back, instead of letting the source
  heartbeat turn yellow first.
- The Tunnel health panel drops its explainer line.
- Higher minimum versions of SQLAlchemy, pysnmp, tomlkit, and coverage.

### Fixed

- Reading ages are measured on the server's clock, so a browser whose
  clock runs fast no longer shows "Reading stale" for fresh readings.
- A server's management NIC filed behind its own LLDP chassis keeps its
  cable when its data NICs are heard under the same chassis on another
  switch.
- The collector's first "waiting" message appears even on a machine that
  booted less than a minute ago.

## 0.5.4 (2026-11-23)

### Added

- **OPNsense integration** (read-only): the firewall with its NICs and
  health; its networks and VLANs with DHCP (dnsmasq or Kea), WAN gateways,
  firewall rules and zones, WireGuard peers, services, CARP, and DNS
  blocklist on Networks; the clients it has seen in Discovery (Seen by
  router, or Lease only); and Observations watchlist alarms for a gateway
  down, a stale VPN peer, or a CARP state change. Its API user needs only
  the privileges the Discovery guide lists.
- Networks shows one router at a time, with a picker when several report a
  network, and Pi-holes appear there before any UniFi snapshot.
- **Settings → API tokens**: scoped tokens for programs, and a standalone
  MikroTik (MNDP) listener that reports from another network segment with
  one.
- Users can change their password from Profile.
- Home's link cards include Cluster and Networks.
- Each release publishes a multi-architecture container image to ghcr.io.

### Changed

- One web server and one collector per database: a second server shows a
  holding page that can take over, step aside, or fork the database, and a
  one-off `collector --once` can run beside the running collector.
- Discovery's map leaves out unplugged, unlinked devices and draws Wi-Fi
  links as visible dashes.
- A wired NUT server's cable replaces the client feed's copy of it.
- The guides and website cover OPNsense (with the privileges it needs),
  API tokens, and the standalone MNDP listener.

### Fixed

- Password-protected Pi-hole v6 is read correctly, and a Pi-hole credential
  is only ever sent to a confirmed Pi-hole.
- Observations no longer warns about network clients that come and go;
  one you added to inventory still warns when it goes quiet.
- A server NIC the UniFi controller files behind the server's own LLDP
  chassis keeps its cable to the switch port that hears it.
- The API reference shows token-only routes as needing an API token, not
  an administrator session.

## 0.5.3 (2026-11-17)

### Added

- **Settings → Export and import** moves a whole install to a new host:
  one file with the database and integrations (credentials included),
  imported as a full replace. It replaces the inventory-only backup, so
  older JSON backups cannot be imported.
- ZFS pools show scrub and resilver progress with the time left, and the
  Storage tab refreshes itself.
- A sample Kubernetes manifest (`deploy/kubernetes.yaml`) and notes on
  running there, including layer-2 discovery.
- Certificate settings can turn checks off for a controller reached by IP
  address with a self-signed certificate.

### Changed

- Containers collect every 60 seconds by default.
- Settings no longer links the Widgets gallery; its address still works.

### Fixed

- A deleted integration no longer lingers in the header or holds on to its
  name: deleting removes what it discovered (inventory is kept), and a
  migration clears integrations deleted earlier.

## 0.5.2 (2026-11-16)

### Changed

- The container image runs Python 3.15.
- Gunicorn 27, plus newer minimum versions of pysnmp, SQLAlchemy, Alembic, and argon2-cffi.

## 0.5.1 (2026-11-16)

First public release.

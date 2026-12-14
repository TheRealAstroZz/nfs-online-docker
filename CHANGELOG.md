# Changelog

All notable changes to NFS Online Docker. Versioning follows
[Semantic Versioning](https://semver.org/). The game-server code is based on
NFS Online Server by moio9; the upstream version included in each release is
listed with it.

## 1.0.0 — 2026-12-14

First release. Based on NFS Online Server **1.1.3** (classic V958,
carbon V875, client 0.2.22, upstream commit `96699af`).

### Docker
* Docker image and compose file for ZimaOS/CasaOS (host networking,
  persistent volumes for config, data, client configs and logs).
* Supervising entrypoint: volume seeding, port pre-flight check with a clear
  message instead of a restart loop, health check, restart on service crash,
  automatic backups at start and every 24 hours, log rotation.
* Code is bind-mounted from the host; `docker/update.sh` installs updates
  without rebuilding the image (pre-check in a throw-away container, backup,
  health wait, automatic rollback, `--rollback`).

### Player portal (port 20980)
* Setup wizard in the browser on first start, protected by a setup code.
* Self-registration (open, invite code or closed), ready-to-use client
  packages per game (32-bit ASI loader, plug-in, pre-configured INI),
  leaderboards, player pages, online players, latest races, news.

### Admin area
* In-game news for Underground 2 and Most Wanted, live without restart.
* Player management: kick, ban/unban, disable/enable, new password,
  portal admins.
* Server settings (address, games, portal options) with configuration check
  and service restart from the browser.
* Diagnose sessions: one ZIP with the server logs of the session, recorded
  races, redacted config, uploaded client logs and notes.

### Server and CLI
* `check` reports every configuration error and warning at once (port
  collisions incl. relay range, ports used by other programs, loopback
  address, exposed DLC page, open authentication, NAT port mismatches).
* `backup create|list|verify|restore|prune`, `db check`.
* `stats export|import|reset-all` (JSON/CSV).
* `portal-admin`, `configure --games`.
* Editable news file `data/news.json` served by the Classic web gateway.
* Fixed an undefined type annotation in `server/classic/lobby/ranking.py`.

### Project
* Tests for all additions, CI lint job (ruff), release workflow and
  `tools/build_bundle.sh`.

# NFS Online Server in Docker (ZimaOS / CasaOS / plain Docker)

## 1. Install

```bash
# on the Docker host, e.g. ZimaOS via SSH
mkdir -p /DATA/AppData/nfs-online
cd /DATA/AppData/nfs-online
# unpack the release zip (nfs-online-docker-<version>.zip) into ./src, then:
cd src
docker build -t nfs-online-server:latest .
cp docker/update.sh ../update.sh
```

Then start it (no editing needed) with either

* `docker compose up -d`, or
* ZimaOS: App Store -> "+" -> *Install a customized app* -> Import ->
  paste `docker-compose.yml`.

ZimaOS cannot build images from the UI, which is why step 1 builds the image
via SSH and the compose file only references `image: nfs-online-server:latest`.

### Setup in the browser

Open `http://<server>:20980` - a new server redirects to the setup wizard.
Enter the setup code from the log (`docker logs nfs-online 2>&1 | grep Setup-Code`),
then choose the server address (LAN IP or DNS name; suggestions are shown),
the games, the portal name and registration mode, and your admin account.
The game services restart with the new address within a few seconds and the
client packages in the portal already contain it.

Everything can be changed later under Admin -> Server. Values saved there win
over `NFS_PUBLIC_HOST` / `NFS_GAMES` in the compose file.

## Updates (no rebuild)

The compose file mounts the code from `src/` into the container, so the image
is only a Python runtime. To install a new version:

```bash
# copy nfs-online-update-*.zip to /DATA/AppData/nfs-online/, then
sh /DATA/AppData/nfs-online/update.sh nfs-online-update-XYZ.zip
```

`update.sh` checks the new code in a throw-away container (syntax and your
`config/server.toml`), backs up `data/` + `config/` to `backups/`, keeps the
old code in `src.prev/`, restarts and waits until the container is healthy.
If it does not become healthy it rolls back automatically.

| Command | Effect |
|---|---|
| `sh update.sh <zip>` | install an update |
| `sh update.sh --tests <zip>` | also run the full test suite first (~2 min) |
| `sh update.sh --rollback` | go back to the previous code |

The image is rebuilt automatically only when the Dockerfile changed.

## 2. Player portal

`http://<server>:20980` - players create their own account, download a
ready-to-use client package per game (32-bit `dinput8.dll` + `.asi` + `.ini`
already pointing at `NFS_PUBLIC_HOST`) and see leaderboards, player pages,
who is online and the latest races.

| Variable | Default | Meaning |
|---|---|---|
| `NFS_PORTAL` | `on` | `off` disables the portal |
| `NFS_PORTAL_LISTEN` | `0.0.0.0:20980` | listen address |
| `NFS_PORTAL_TITLE` | `NFS Online` | site title |
| `NFS_PORTAL_INVITE_CODE` | empty | if set, required to register |
| `NFS_PORTAL_REGISTRATION` | `on` | `off` hides registration |
| `NFS_PORTAL_REGISTER_LIMIT` | `20` | registrations per IP and hour |

### Admin area and in-game news

`http://<server>:20980/admin` - log in with a normal game account that was
made a portal admin:

```bash
docker exec nfs-online nfs portal-admin add GOKU     # list / remove work too
```

Tabs: **News** (in-game news), **Spieler** (kick, ban/unban, disable,
set a new password, grant/revoke portal admin) and **Diagnose** (record a
play session for bug reports: server logs of exactly that period, recorded
races, redacted config, client logs uploaded by players at `/diagnose`, notes;
downloadable as one ZIP).

The news tab edits the news page shown in Underground 2 and Most Wanted
(online menu -> News). Changes are live immediately, no restart. The text is
stored in `data/news.json` and also shown on the dashboard. Carbon has no
news page.

For access from the Internet put it behind a reverse proxy with HTTPS
(e.g. Nginx Proxy Manager -> `http://<server>:20980`) and set an invite code.

## 3. First account (CLI)

```bash
docker exec -it nfs-online nfs account create DRIVER --persona DRIVER
docker exec -it nfs-online nfs account list
```

Omit `--password` so the password is asked for interactively.

## 4. Daily administration

| Task | Command |
|---|---|
| Status | `docker exec nfs-online nfs status` |
| Logs | `docker logs -f nfs-online` (or `/DATA/AppData/nfs-online/logs/`) |
| Kick | `docker exec nfs-online nfs kick ACCOUNT` |
| Ban / unban | `docker exec nfs-online nfs account ban ACCOUNT` / `unban` |
| Reset password | `docker exec -it nfs-online nfs account password ACCOUNT` |
| Carbon DLC | `docker exec nfs-online nfs dlc show ACCOUNT` |
| U2/MW stats | `docker exec nfs-online nfs stats --help` |
| Player reports | `docker exec nfs-online nfs reports --help` |
| Restart | `docker restart nfs-online` |
| Check config | `docker exec nfs-online nfs check` (lists every problem and warning) |
| Backups | `docker exec nfs-online nfs backup list` / `backup create [label]` |
| Restore | `docker exec nfs-online nfs backup restore <number>` then `docker restart nfs-online` |
| Data integrity | `docker exec nfs-online nfs db check` |
| Stats export/import | `docker exec nfs-online nfs stats --game u2 export --out data/u2.json` / `import` |
| Reset a game's ranking | `docker exec nfs-online nfs stats --game mw reset-all --yes` |

Do not run `nfs start`/`nfs stop` inside the container: the entrypoint
supervises the services and restarts the container if a service stops.

## 5. Volumes

| Host path | Container | Content |
|---|---|---|
| `.../config` | `/app/config` | `server.toml` - all server settings |
| `.../data` | `/app/data` | accounts, rankings, Carbon progression, DLC |
| `.../clients` | `/app/clients` | client INIs with the configured host |
| `.../logs` | `/app/logs` | service logs |

Empty volumes are seeded on first start. After an image upgrade, new default
files are added; existing files are never overwritten.

Backups: the container creates a consistent backup of `data/` (SQLite online
backup, checksums, integrity check) at every start and every 24 hours in
`data/backups/` and keeps the newest 14 automatic ones (`NFS_BACKUP_KEEP`,
`NFS_BACKUP_INTERVAL_HOURS`). Manual backups (`nfs backup create`) are never
deleted automatically. A restore while the server runs is staged and applied
on the next start, after saving the current state as `before-restore`.

## 6. Environment variables

| Variable | Meaning |
|---|---|
| `NFS_PUBLIC_HOST` | Host/IP the clients connect to; written to `server.toml` and the client INIs at every start |
| `NFS_LOCAL_IPV4` | LAN IPv4 advertised to clients (default: auto-detect) |
| `NFS_PUBLIC_IPV4` | Public IPv4 if DNS resolution of the host is not wanted |
| `NFS_GAMES` | `u2`, `mw`, `carbon` or a comma list (default: `DEFAULT_GAMES`) |
| `NFS_LOG_ROTATE_MB` | rotate a service log above this size (default 25, one old copy `*.log.1`) |
| `NFS_IPC_SECRET` | Optional fixed Messenger IPC secret (>= 32 characters) |

## 7. Ports

Host networking is used, so nothing has to be mapped. For a firewall or a
router port forward (Internet play) open:

| Game | TCP | UDP |
|---|---|---|
| all (Messenger) | 13505 | |
| Underground 2 | 20921, 20922, 20923 | 20000-20005 |
| Most Wanted | 30920, 30921, 20923 | 20000-20005 |
| Carbon | 18210, 18215, 9000 | 19119 |
| Portal | 20980 | |

13506 (Messenger IPC) and 18081 (DLC page) stay on loopback - do not forward.

Before starting, the container checks every configured port. If one is taken
by another program it prints which one and which config key to change, then
retries after 60 seconds instead of crash-looping.

Port 9000 (Carbon Massive Ads) is also Portainer's default port. If something
else uses it, change `MAD_LISTEN`/`MAD_PUBLIC_PORT` in `config/server.toml`.

### Bridge networking instead of host

Remove `network_mode: host`, add a `ports:` list with the ports above
(`"20000-20005:20000-20005/udp"` etc.) and set `NFS_LOCAL_IPV4` to the host's
LAN IP, otherwise the container's internal address is advertised.

## 8. Clients

Easiest: download from the portal. Manually: copy `dinput8.dll` (32-bit
Ultimate ASI Loader, NOT x64), the `.asi` and the `.ini` next to the game exe.
The INIs in the `clients` volume already contain `NFS_PUBLIC_HOST`.
Rebuild the ASI files with `source/client-zig/build_linux.sh` (Zig 0.16).

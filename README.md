# NFS Online Docker

**Self-hosted online server for Need for Speed Underground 2, Most Wanted (2005) and Carbon — packaged for Docker / ZimaOS, with a player web portal, admin area and browser setup.**

> This project is built on **[NFS Online Server](https://github.com/moio9/NFS-Online-Server) by [moio9](https://github.com/moio9)**.
> All the hard work — the reverse-engineered EA protocols, lobby, race relay, rankings and the
> Windows client plug-ins — is theirs. This repository adds Docker packaging, a web portal,
> administration tools and a few maintenance features on top.
> **Thank you, moio9!** If you like this, please star and support the original project
> ([PayPal](https://paypal.me/moioyoyo)). See [CREDITS.md](CREDITS.md).

*Deutsche Kurzanleitung: [weiter unten](#deutsch).*

![Dashboard](docs/screenshots/dashboard.png)

## Features

**From the original project** — server emulation for U2, MW and Carbon (login, lobby, matchmaking,
EA Messenger, race relay, rankings, Carbon DLC), Windows ASI client plug-ins, CLI administration.

**Added here**

| | |
|---|---|
| 🐳 **Docker / ZimaOS** | One container, host networking, persistent volumes, health check, supervisor that restarts crashed services |
| 🧭 **Setup in the browser** | First start opens a wizard: server address (with suggestions), games, portal name, registration mode, admin account |
| 🌐 **Player portal** (port 20980) | Self-registration (open / invite code / closed), ready-to-use client downloads per game (32-bit ASI loader + plug-in + pre-configured INI), leaderboards, player pages, who is online, latest races |
| 🛠️ **Admin area** | Edit the **in-game news** of U2/MW live · manage players (kick, ban, disable, reset password, admins) · server settings · diagnose sessions that bundle logs for bug reports |
| 🔄 **Updates without rebuild** | `update.sh` checks the new version in a throw-away container, backs up, swaps the code, waits for healthy, **rolls back automatically** |
| 💾 **Backups & integrity** | Automatic consistent backups (SQLite online backup, checksums), staged restore, `db check` |
| ✅ **Config check** | `nfs check` reports every problem at once (port collisions, ports used by other programs, loopback address, exposed admin pages, ...) |
| 📊 **Ranking tools** | `stats export / import / reset-all` (JSON/CSV) |

<p>
<img src="docs/screenshots/setup.png" width="32%" alt="Setup wizard">
<img src="docs/screenshots/admin-players.png" width="32%" alt="Player management">
<img src="docs/screenshots/admin-news.png" width="32%" alt="In-game news editor">
</p>

## Quick start (Docker)

Requirements: a Linux host with Docker (tested layout: ZimaOS/CasaOS), the games on the players' PCs.

1. **Download** `nfs-online-docker-<version>.zip` from the [latest release](../../releases/latest).
   It already contains the built client plug-ins and the ASI loader.
2. **Install** (paths are the ZimaOS defaults — adjust `docker-compose.yml` for other hosts):

   ```bash
   mkdir -p /DATA/AppData/nfs-online && cd /DATA/AppData/nfs-online
   unzip ~/nfs-online-docker-*.zip && mv nfs-online-docker src
   cd src
   docker build -t nfs-online-server:latest .
   cp docker/update.sh ../update.sh
   docker compose up -d
   ```

3. **Set up** — open `http://<server-ip>:20980`, enter the setup code from
   `docker logs nfs-online 2>&1 | grep Setup-Code` and fill in the form.
4. **Play** — players register on the portal, download the package for their game and copy its
   content **next to the game exe** (`speed2.exe`, `speed.exe`, `NFSC.exe`).

**Updating:** download the new release zip, then `sh /DATA/AppData/nfs-online/update.sh nfs-online-docker-<version>.zip`.

Full documentation (ports, volumes, environment variables, admin commands, backups):
**[docker/README.md](docker/README.md)**. Running without Docker: see the original
[upstream README](docs/upstream-README.md).

### Ports

| Game | TCP | UDP |
|---|---|---|
| all (Messenger) | 13505 | |
| Underground 2 | 20921, 20922, 20923 | 20000–20005 |
| Most Wanted | 30920, 30921, 20923 | 20000–20005 |
| Carbon | 18210, 18215, 9000 | 19119 |
| Web portal | 20980 | |

For Internet play forward these ports and use a DNS name as server address.

### Game requirements and troubleshooting

* **Carbon** needs the PC executable **v1.4**; **Most Wanted** should be patched to **1.3**.
* Use the **32-bit** `dinput8.dll` from the portal package — the x64 build does not load.
* After starting the game a `net_*.log` must appear next to the exe; if not, the plug-in is not loaded.
* Games under `C:\Program Files (x86)` may write the log to `%LOCALAPPDATA%\VirtualStore\…`.
* No original game files are included or distributed.

## Building from source

```bash
./tools/fetch_asi_loader.sh                 # 32-bit Ultimate ASI Loader for the portal
(cd source/client-zig && ./build_linux.sh)  # client plug-ins, needs Zig 0.16.0
./tools/build_bundle.sh                     # release zip in dist/
```

Tests: see [CONTRIBUTING.md](CONTRIBUTING.md). Releases are built by GitHub Actions when a tag
`v<docker/VERSION>` (e.g. `v1.0.0`) is pushed.

## License and credits

* Server and client code: **AGPL-3.0-or-later** — © moio9 and contributors ([LICENSE](LICENSE), [LICENSE-NOTICE.md](LICENSE-NOTICE.md)).
  Modifications in this repository are under the same license; see [CREDITS.md](CREDITS.md) and [CHANGELOG.md](CHANGELOG.md).
* `virus.zig`: LGPL-3.0-only (NicknineTheEagle/NFSCarbonDLCUnlocker).
* Ultimate ASI Loader (downloaded at build time): MIT, © ThirteenAG.
* Need for Speed is a trademark of Electronic Arts. This is an unofficial fan project, not affiliated with or endorsed by EA.

---

<a id="deutsch"></a>
## Deutsch

**Eigener Online-Server für NFS Underground 2, Most Wanted und Carbon** – als Docker-Container
(z. B. auf ZimaOS) mit Spielerportal, Admin-Bereich und Einrichtung im Browser.
Basiert auf [NFS Online Server von moio9](https://github.com/moio9/NFS-Online-Server) – vielen Dank dafür!

**Installation**

1. Die ZIP aus dem [neuesten Release](../../releases/latest) herunterladen.
2. Per SSH auf dem Server:
   ```bash
   mkdir -p /DATA/AppData/nfs-online && cd /DATA/AppData/nfs-online
   unzip ~/nfs-online-docker-*.zip && mv nfs-online-docker src
   cd src && docker build -t nfs-online-server:latest .
   cp docker/update.sh ../update.sh && docker compose up -d
   ```
3. Im Browser `http://<server-ip>:20980` öffnen, den Setup-Code aus
   `docker logs nfs-online 2>&1 | grep Setup-Code` eingeben und Server-Adresse, Spiele und
   Admin-Account festlegen.
4. Mitspieler legen im Portal einen Account an, laden das Paket für ihr Spiel herunter und kopieren
   den Inhalt **neben die Spiel-exe**.

**Update:** neue Release-ZIP herunterladen und `sh /DATA/AppData/nfs-online/update.sh <zip>` ausführen –
bei Problemen wird automatisch zurückgerollt (`--rollback` geht auch manuell).

**Admin-Bereich** (`/admin`, Login mit deinem Spiel-Account): In-Game-News für U2/MW bearbeiten,
Spieler kicken/sperren/Passwort zurücksetzen, Server-Einstellungen, Diagnose-Sessions für Fehlerberichte.

**Häufige Probleme:** „Cannot connect to EA Nation“ → prüfen, ob neben der exe eine `net_*.log`
entsteht (sonst fehlt die 32-Bit-`dinput8.dll`), Carbon muss Version 1.4 sein.

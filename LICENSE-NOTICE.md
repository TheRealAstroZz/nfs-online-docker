# License notice

Original project code is licensed under `AGPL-3.0-or-later`. The full text is in [`LICENSE`](LICENSE).

Contributions are accepted under `AGPL-3.0-or-later` unless agreed otherwise before submission.

`source/client-zig/src/carbon/virus.zig` is separately licensed under `LGPL-3.0-only` and adapts the Virus vinyl visibility behavior from `NicknineTheEagle/NFSCarbonDLCUnlocker`. Its source header and the applicable texts in [`LICENSES/LGPL-3.0.txt`](LICENSES/LGPL-3.0.txt) and [`LICENSES/GPL-3.0.txt`](LICENSES/GPL-3.0.txt) must be preserved with distributions containing that code.

Need for Speed and related names are trademarks of Electronic Arts. This unofficial project is not affiliated with or endorsed by Electronic Arts.

SPDX project identifier: `AGPL-3.0-or-later`.

## Modifications in this repository

This repository (NFS Online Docker, maintained by TheRealAstroZz) is a
modified version of NFS Online Server by moio9
(https://github.com/moio9/NFS-Online-Server), based on upstream commit
`96699af`. Modifications started on 2026-12-13 and are licensed under
`AGPL-3.0-or-later` as well. Added or changed areas:

* new: `Dockerfile`, `docker-compose.yml`, `docker/`, `portal/`,
  `server/common/config_lint.py`, `server/common/maintenance.py`,
  `server/common/news.py`, `tools/build_bundle.sh`,
  `tools/fetch_asi_loader.sh`, `.github/workflows/release.yml`, tests for these;
* changed: `nfs_online.py` (check, backup, db, portal-admin, configure
  --games), `server/classic/ea/web.py` (editable news),
  `server/classic/admin/stats.py` (export/import/reset-all),
  `server/classic/lobby/ranking.py` (type-only import), `TODO.md`,
  `.github/workflows/ci.yml`, documentation.

Details and dates: [CHANGELOG.md](CHANGELOG.md) and the git history.
The player portal makes the complete corresponding source available via the
repository link in its footer (AGPL-3.0 section 13).

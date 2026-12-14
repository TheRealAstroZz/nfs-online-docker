# Credits

## Original project

**NFS Online Server** by **moio9** — https://github.com/moio9/NFS-Online-Server

The complete game-server emulation (EA bootstrap, lobby and Messenger
protocols, FESL/Theater for Carbon, race relay and rebroadcaster, rankings,
account database, DLC handling) and the Windows ASI client plug-ins for
Underground 2, Most Wanted and Carbon were created by moio9 and the
contributors of that project. This repository starts from upstream commit
`96699af` ("Fix Carbon Xbox dynamic billboard textures") and keeps its full
history.

Please support the original author: https://paypal.me/moioyoyo

## Other third-party work

* `source/client-zig/src/carbon/virus.zig` adapts the Virus vinyl visibility
  behaviour from **NicknineTheEagle/NFSCarbonDLCUnlocker** (LGPL-3.0-only).
* **Ultimate ASI Loader** by **ThirteenAG** (MIT) is downloaded at build time
  and shipped in the client packages of the player portal.

## This repository

Docker edition, player portal, administration and maintenance tools by
**TheRealAstroZz**, released under the same license (AGPL-3.0-or-later).
The list of changes is in [CHANGELOG.md](CHANGELOG.md) and summarised in
[LICENSE-NOTICE.md](LICENSE-NOTICE.md).

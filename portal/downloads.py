"""Build the per-game client packages (ZIP) offered by the portal."""

from __future__ import annotations

import io
import threading
import zipfile
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ClientPackage:
    game: str          # "u2" | "mw" | "carbon"
    title: str
    folder: str        # folder name inside the ZIP
    client_dir: str    # directory under clients/
    asi: str
    ini: str
    exe: str


PACKAGES: dict[str, ClientPackage] = {
    "u2": ClientPackage("u2", "Need for Speed Underground 2", "NFS Underground 2 Online",
                        "underground2", "net_u2.asi", "net_u2.ini", "speed2.exe"),
    "mw": ClientPackage("mw", "Need for Speed Most Wanted", "NFS Most Wanted Online",
                        "most-wanted", "net_mw.asi", "net_mw.ini", "speed.exe"),
    "carbon": ClientPackage("carbon", "Need for Speed Carbon", "NFS Carbon Online",
                            "carbon", "net_carbon.asi", "net_carbon.ini", "NFSC.exe"),
}

README = """{title} - Online-Client
=========================================

Server: {host}

Installation
------------
1. Alle Dateien aus diesem Ordner direkt in den Spielordner kopieren,
   also neben die {exe}:

     {exe}
     dinput8.dll        (Ultimate ASI Loader, 32-Bit)
     {asi}
     {ini}

2. Spiel starten und im Online-Menue mit deinem Portal-Account einloggen.

Wenn es nicht klappt
--------------------
* Nach dem Spielstart muss im Spielordner eine Datei {log} entstehen.
  Fehlt sie, wird das Plugin nicht geladen: Liegt dinput8.dll im Spielordner?
  Es muss die 32-Bit-Version sein (die aus diesem Paket).
* Liegt das Spiel unter "C:\\Programme (x86)", legt Windows die Log-Datei evtl.
  unter %LOCALAPPDATA%\\VirtualStore\\... ab. Am einfachsten das Spiel einmal
  als Administrator starten oder in einen anderen Ordner installieren.
* Keine anderen Online-Patches/Plugins verwenden, die denselben Netzwerk-Code
  patchen.
* Fuer einen anderen Server nur die Zeilen "host = ..." in {ini} aendern.

Lizenzen
--------
{asi}: AGPL-3.0-or-later, Quellcode: https://github.com/moio9/NFS-Online-Server
dinput8.dll: Ultimate ASI Loader von ThirteenAG, MIT-Lizenz (siehe LICENSES).
"""


class PackageBuilder:
    def __init__(self, app_root: Path, loader_dir: Path, host: str) -> None:
        self.app_root = app_root
        self.loader_dir = loader_dir
        self.host = host
        self._cache: dict[str, tuple[tuple, bytes]] = {}
        self._lock = threading.Lock()

    def _asi_path(self, package: ClientPackage) -> Path | None:
        candidates = (
            self.app_root / "clients" / package.client_dir / package.asi,
            self.app_root / "source" / "client-zig" / "zig-out" / "bin" / package.asi,
        )
        return next((path for path in candidates if path.is_file()), None)

    def _ini_path(self, package: ClientPackage) -> Path:
        return self.app_root / "clients" / package.client_dir / package.ini

    def available(self, game: str) -> bool:
        package = PACKAGES.get(game)
        return bool(
            package
            and self._asi_path(package)
            and self._ini_path(package).is_file()
            and (self.loader_dir / "dinput8.dll").is_file()
        )

    def build(self, game: str) -> tuple[str, bytes] | None:
        package = PACKAGES.get(game)
        if package is None or not self.available(game):
            return None
        asi = self._asi_path(package)
        ini = self._ini_path(package)
        loader = self.loader_dir / "dinput8.dll"
        assert asi is not None
        licenses = sorted(
            path for path in (self.app_root / "source" / "client-zig" / "LICENSES").glob("*")
            if path.is_file()
        )
        signature = tuple(
            (str(path), path.stat().st_mtime_ns, path.stat().st_size)
            for path in (asi, ini, loader, *licenses)
        ) + (self.host,)
        with self._lock:
            cached = self._cache.get(game)
            if cached and cached[0] == signature:
                return f"{package.folder}.zip", cached[1]
            buffer = io.BytesIO()
            root = package.folder
            with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
                archive.write(asi, f"{root}/{package.asi}")
                archive.writestr(f"{root}/{package.ini}",
                                 ini.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\n", "\r\n"))
                archive.write(loader, f"{root}/dinput8.dll")
                readme = README.format(
                    title=package.title, host=self.host, exe=package.exe, asi=package.asi,
                    ini=package.ini, log=package.asi.replace(".asi", ".log"),
                )
                archive.writestr(f"{root}/LIESMICH.txt", readme.replace("\n", "\r\n"))
                for path in licenses:
                    archive.write(path, f"{root}/LICENSES/{path.name}")
                ual_license = self.loader_dir / "LICENSE.md"
                if ual_license.is_file():
                    archive.write(ual_license, f"{root}/LICENSES/Ultimate-ASI-Loader-MIT.txt")
            data = buffer.getvalue()
            self._cache[game] = (signature, data)
            return f"{package.folder}.zip", data

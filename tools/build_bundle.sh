#!/usr/bin/env bash
# Build the ready-to-run release bundle:
#   dist/nfs-online-docker-<version>.zip  (folder nfs-online-docker/)
# containing the source, the built Windows client plug-ins (clients/*/*.asi)
# and the 32-bit ASI loader for the portal. Requires Zig 0.16.0 (ZIG=...),
# curl, unzip, zip and python3.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VERSION="$(head -n1 "$ROOT/docker/VERSION")"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

cd "$ROOT"
"$ROOT/source/client-zig/build_linux.sh"
"$ROOT/tools/fetch_asi_loader.sh"

STAGE="$WORK/nfs-online-docker"
mkdir -p "$STAGE"
if git -C "$ROOT" rev-parse --git-dir >/dev/null 2>&1; then
    git -C "$ROOT" archive HEAD | tar -x -C "$STAGE"
else
    cp -a "$ROOT/." "$STAGE/"
fi
cp source/client-zig/zig-out/bin/net_u2.asi     "$STAGE/clients/underground2/"
cp source/client-zig/zig-out/bin/net_mw.asi     "$STAGE/clients/most-wanted/"
cp source/client-zig/zig-out/bin/net_carbon.asi "$STAGE/clients/carbon/"
mkdir -p "$STAGE/portal/vendor/ual"
cp portal/vendor/ual/dinput8.dll "$STAGE/portal/vendor/ual/"
rm -rf "$STAGE/docs/screenshots" "$STAGE/.github"

mkdir -p "$ROOT/dist"
OUT="$ROOT/dist/nfs-online-docker-$VERSION.zip"
rm -f "$OUT"
(cd "$WORK" && zip -qr "$OUT" nfs-online-docker)
echo "Bundle: $OUT"

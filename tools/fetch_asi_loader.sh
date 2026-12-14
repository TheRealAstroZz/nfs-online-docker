#!/usr/bin/env sh
# Download the 32-bit Ultimate ASI Loader (MIT, ThirteenAG) that the player
# portal ships inside every client package. It is not stored in git.
# The upstream project re-uploads release assets, so the download is checked
# for being a 32-bit Windows DLL instead of a fixed checksum.
set -eu
VERSION="v10.1.3"
URL="https://github.com/ThirteenAG/Ultimate-ASI-Loader/releases/download/${VERSION}/Ultimate-ASI-Loader.zip"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TARGET="$ROOT/portal/vendor/ual"

mkdir -p "$TARGET"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
echo "Downloading Ultimate ASI Loader $VERSION ..."
curl -fsSL -o "$tmp/ual.zip" "$URL"
unzip -o -q "$tmp/ual.zip" dinput8.dll -d "$tmp"
# PE check without extra tools: "MZ", PE header, machine 0x014c (i386)
python3 - "$tmp/dinput8.dll" <<'PY'
import struct, sys
data = open(sys.argv[1], "rb").read()
offset = struct.unpack_from("<I", data, 0x3C)[0]
ok = data[:2] == b"MZ" and data[offset:offset + 4] == b"PE\0\0" and struct.unpack_from("<H", data, offset + 4)[0] == 0x14C
sys.exit(0 if ok else "dinput8.dll is not a 32-bit Windows DLL")
PY
mv "$tmp/dinput8.dll" "$TARGET/dinput8.dll"
echo "OK: $TARGET/dinput8.dll"

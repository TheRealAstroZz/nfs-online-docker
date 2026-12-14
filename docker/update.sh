#!/bin/sh
# NFS Online Server - code update with automatic rollback.
#
#   sh /DATA/AppData/nfs-online/update.sh nfs-online-update.zip   # install update
#   sh /DATA/AppData/nfs-online/update.sh --rollback              # back to previous code
#   sh /DATA/AppData/nfs-online/update.sh --tests update.zip      # also run test suite first
#
# What it does:
#   1. unpacks the ZIP into a staging folder and checks it in a throw-away
#      container (syntax, configuration, optional unit tests),
#   2. backs up the player data (data/) and the current code (src.prev/),
#   3. stops the container, replaces src/ in place, starts it again,
#   4. waits until the container reports "healthy" - otherwise it restores
#      the previous code automatically.
# config/, data/, clients/ and logs/ are never replaced by an update.
set -eu

BASE="${NFS_BASE:-/DATA/AppData/nfs-online}"
CONTAINER="${NFS_CONTAINER:-nfs-online}"
IMAGE="${NFS_IMAGE:-nfs-online-server:latest}"
SRC="$BASE/src"
PREV="$BASE/src.prev"
STAGE="$BASE/.update-staging"
BACKUPS="$BASE/backups"
HEALTH_TIMEOUT="${NFS_HEALTH_TIMEOUT:-150}"

# The script may overwrite itself (src/docker/update.sh); run from a copy.
if [ "${NFS_UPDATE_REEXEC:-}" != "1" ]; then
    tmp="$(mktemp /tmp/nfs-update.XXXXXX)"
    cp "$0" "$tmp"
    NFS_UPDATE_REEXEC=1 exec sh "$tmp" "$@"
fi

say()  { printf '\033[1;36m[update]\033[0m %s\n' "$*"; }
fail() { printf '\033[1;31m[update] FEHLER:\033[0m %s\n' "$*" >&2; exit 1; }

replace_dir_contents() {
    # Keep the directory itself (Docker bind mounts reference its inode).
    # Only basic tools: ZimaOS has no find/xargs.
    target="$1"; source="$2"
    mkdir -p "$target"
    for entry in "$target"/* "$target"/.[!.]* "$target"/..?*; do
        [ -e "$entry" ] || [ -L "$entry" ] || continue
        rm -rf "$entry"
    done
    cp -a "$source/." "$target/"
}

version_of() {
    if [ -f "$1/docker/VERSION" ]; then head -n1 "$1/docker/VERSION"; else echo "unbekannt"; fi
}

wait_healthy() {
    waited=0
    while [ "$waited" -lt "$HEALTH_TIMEOUT" ]; do
        status="$(docker inspect -f '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' "$CONTAINER" 2>/dev/null || echo missing)"
        case "$status" in
            "running healthy") return 0 ;;
            missing) return 1 ;;
        esac
        sleep 5; waited=$((waited + 5))
        printf '.'
    done
    echo
    return 1
}

restart_container() {
    mounts="$(docker inspect -f '{{range .Mounts}}{{.Destination}};{{end}}' "$CONTAINER" 2>/dev/null || true)"
    if [ -n "$mounts" ] && ! printf '%s' "$mounts" | grep -q '^/app;\|;/app;'; then
        # Container from the old setup (code baked into the image): recreate it
        # once with the new compose file that mounts src/ as /app.
        say "stelle Container auf gemounteten Code um (einmalig)"
        docker rm -f "$CONTAINER" >/dev/null
    fi
    if docker inspect "$CONTAINER" >/dev/null 2>&1; then
        docker start "$CONTAINER" >/dev/null
    else
        (cd "$SRC" && docker compose -f docker-compose.yml up -d)
    fi
}

rollback() {
    [ -d "$PREV" ] || fail "kein vorheriger Stand ($PREV) vorhanden"
    say "stelle vorherigen Code wieder her ($(version_of "$PREV"))"
    docker stop -t 30 "$CONTAINER" >/dev/null 2>&1 || true
    replace_dir_contents "$SRC" "$PREV"
    restart_container
    if wait_healthy; then
        echo; say "Rollback erfolgreich - Server läuft wieder mit $(version_of "$SRC")."
    else
        fail "auch nach dem Rollback nicht healthy - bitte 'docker logs $CONTAINER' prüfen"
    fi
}

RUN_TESTS=0
case "${1:-}" in
    --rollback) rollback; exit 0 ;;
    --tests) RUN_TESTS=1; shift ;;
    -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
esac

ZIP="${1:-}"
if [ -z "$ZIP" ]; then
    ZIP="$(ls -t "$BASE"/nfs-online-update*.zip "$BASE"/nfs-online-docker*.zip 2>/dev/null | head -n1 || true)"
    [ -n "$ZIP" ] || fail "keine Update-ZIP angegeben und keine in $BASE gefunden"
fi
[ -f "$ZIP" ] || fail "Datei nicht gefunden: $ZIP"
for tool in unzip tar sha256sum cut mktemp docker; do
    command -v "$tool" >/dev/null || fail "'$tool' fehlt auf diesem System"
done

# 1. unpack ---------------------------------------------------------------
say "entpacke $(basename "$ZIP")"
rm -rf "$STAGE"; mkdir -p "$STAGE"
unzip -q "$ZIP" -d "$STAGE"
NEW="$STAGE"
if [ ! -f "$NEW/nfs_online.py" ]; then
    for candidate in "$STAGE"/*/; do
        if [ -f "${candidate}nfs_online.py" ]; then NEW="${candidate%/}"; break; fi
    done
fi
[ -f "$NEW/nfs_online.py" ] && [ -f "$NEW/docker/entrypoint.py" ] || fail "das ist kein NFS-Online-Paket"
say "aktuell: $(version_of "$SRC")  ->  neu: $(version_of "$NEW")"

# 2. image rebuild only when the runtime (Dockerfile) changed --------------
new_hash="$(sha256sum "$NEW/Dockerfile" | cut -c1-16)"
old_hash="$(docker image inspect -f '{{index .Config.Labels "nfs.dockerfile"}}' "$IMAGE" 2>/dev/null || true)"
if [ "$new_hash" != "$old_hash" ]; then
    say "Dockerfile hat sich geändert - baue Image neu (einmalig, 1-2 Minuten)"
    docker build -q --label "nfs.dockerfile=$new_hash" -t "$IMAGE" "$NEW" >/dev/null || fail "Image-Build fehlgeschlagen"
fi

# 3. check the new code in a throw-away container --------------------------
say "prüfe neuen Code"
docker run --rm --entrypoint python -v "$NEW:/app" -w /app "$IMAGE" -m compileall -q server portal nfs_online.py docker >/dev/null \
    || fail "Syntaxfehler im neuen Code - Update abgebrochen, nichts geändert"
docker run --rm --entrypoint python -v "$NEW:/app" -v "$BASE/config:/app/config:ro" -w /app "$IMAGE" nfs_online.py config check \
    || fail "deine config/server.toml passt nicht zum neuen Code - Update abgebrochen, nichts geändert"
if [ "$RUN_TESTS" = "1" ]; then
    say "führe Tests aus (dauert ca. 2 Minuten)"
    docker run --rm --entrypoint sh -v "$NEW:/app" -w /app "$IMAGE" -c '
        set -e
        python -m unittest discover -s tests -q
        cd server/common  && PYTHONPATH=.. python -m unittest discover -s tests -q
        cd ../classic     && PYTHONPATH=.. python -m unittest discover -s tests -q
        cd ../carbon      && PYTHONPATH=.. python -m unittest discover -s tests -q
    ' || fail "Tests fehlgeschlagen - Update abgebrochen, nichts geändert"
fi

# 4. backups -----------------------------------------------------------------
stamp="$(date +%Y%m%d-%H%M%S)"
mkdir -p "$BACKUPS"
say "stoppe Server"
docker stop -t 30 "$CONTAINER" >/dev/null 2>&1 || true
say "sichere Spielerdaten nach backups/data-$stamp.tar.gz"
tar -czf "$BACKUPS/data-$stamp.tar.gz" -C "$BASE" data config
ls -t "$BACKUPS"/data-*.tar.gz 2>/dev/null | tail -n +11 | while read -r old; do rm -f "$old"; done   # keep 10
if [ -f "$SRC/nfs_online.py" ]; then
    replace_dir_contents "$PREV" "$SRC"
fi

# 5. install -------------------------------------------------------------------
say "installiere neuen Code"
replace_dir_contents "$SRC" "$NEW"
cp "$SRC/docker/update.sh" "$BASE/update.sh"
rm -rf "$STAGE"
say "starte Server"
restart_container
if wait_healthy; then
    echo
    say "Update erfolgreich: $(version_of "$SRC") läuft."
    say "Zurück zur vorherigen Version: sh $BASE/update.sh --rollback"
else
    echo
    say "Server wurde nicht healthy - letzte Log-Zeilen:"
    docker logs --tail 25 "$CONTAINER" 2>&1 || true
    rollback
    exit 1
fi

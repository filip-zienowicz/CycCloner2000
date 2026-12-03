#!/bin/bash
# Pobierz konfigurację i obraz, ale nie restartuj stacji podczas zadania.
set -euo pipefail
DIR="${CYC_DIR:-/opt/cyccloner}"
BASE="https://raw.githubusercontent.com/filip-zienowicz/CycCloner2000/main"
log() { logger -t cyccloner-update -- "$*"; echo "$*"; }
cd "$DIR" || exit 1
exec 9>"$DIR/.update.lock"
flock -n 9 || exit 0

# Socket wewnątrz kontenera naprawdę ma adres loopback (port hosta: brama Docker).
idle() {
    local container busy
    container=$(docker compose ps --status running --quiet cyccloner) || return 1
    [ -n "$container" ] || return 0
    busy=$(docker compose exec -T cyccloner /opt/venv/bin/python -c '
import json, urllib.request
with urllib.request.urlopen("http://127.0.0.1:8080/api/busy", timeout=10) as response:
    data = json.load(response)
if data.get("busy") is not False or data.get("active") != 0:
    raise SystemExit(1)
print("idle")
' 2>/dev/null) || return 1
    [ "$busy" = idle ]
}
if ! idle; then
    log "trwa zadanie lub aplikacja nie odpowiada — aktualizacja odłożona"
    exit 0
fi

staging=$(mktemp -d "$DIR/.update.XXXXXX")
trap 'rm -rf "$staging"' EXIT
mkdir -p "$staging/deploy"
files=(docker-compose.yml .env.example deploy/cyccloner-update.sh
       deploy/cyccloner-update.service deploy/cyccloner-update.timer deploy/install-server.sh)
for file in "${files[@]}"; do
    if ! curl --fail --silent --show-error --location --connect-timeout 10 --max-time 30 \
        "$BASE/$file" -o "$staging/$file" || [ ! -s "$staging/$file" ]; then
        log "nie udało się pobrać $file; zachowuję dotychczasowe pliki"
        exit 1
    fi
done
for script in "$staging"/deploy/*.sh; do
    if ! bash -n "$script"; then
        log "nowy skrypt jest niepoprawny; zachowuję dotychczasowe pliki"
        exit 1
    fi
done
if ! docker compose --env-file "$DIR/.env" --project-directory "$DIR" \
       -f "$staging/docker-compose.yml" config -q; then
    log "nowa konfiguracja jest niepoprawna; zachowuję dotychczasowe pliki"
    exit 1
fi
# Zadanie mogło wystartować podczas pobierania plików.
if ! idle; then
    log "stacja jest zajęta — aktualizacja odłożona"
    exit 0
fi
units_changed=false
for file in "${files[@]}"; do
    if ! cmp -s "$file" "$staging/$file"; then
        case "$file" in
            *.sh) chmod 755 "$staging/$file" ;;
            *.service|*.timer) units_changed=true ;;
        esac
        mv "$staging/$file" "$file"
        log "zaktualizowano $file"
    fi
done
if "$units_changed"; then
    install -m 644 deploy/cyccloner-update.service deploy/cyccloner-update.timer /etc/systemd/system/
    systemctl daemon-reload
    systemctl enable --now cyccloner-update.timer
fi

container_image() {
    local container
    container=$(docker compose ps -a --quiet cyccloner) || return 1
    if [ -n "$container" ]; then
        docker inspect --format '{{.Image}}' "$container"
    fi
}
before=$(container_image)
if ! docker compose pull --quiet; then
    log "docker compose pull nie powiódł się"
    exit 1
fi
# Pull może trwać długo: zawsze ponownie sprawdź stan przed podmianą kontenera.
if ! idle; then
    log "stacja jest zajęta — restart odłożony do następnego przebiegu"
    exit 0
fi
if ! docker compose up -d --no-build --remove-orphans; then
    log "docker compose up nie powiódł się"
    exit 1
fi
after=$(container_image)
if [ "$before" != "$after" ]; then
    log "zaktualizowano obraz CycCloner2000: ${before:-brak} -> ${after:-brak}"
else
    log "obraz CycCloner2000 bez zmian"
fi

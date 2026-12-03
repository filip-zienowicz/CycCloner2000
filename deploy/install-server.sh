#!/bin/bash
# Jednorazowa, ponawialna instalacja stacji Ubuntu 26.04.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo 'Uruchom przez sudo.' >&2; exit 1; }
DIR="${CYC_DIR:-/opt/cyccloner}"
BASE="https://raw.githubusercontent.com/filip-zienowicz/CycCloner2000/main"
if ! command -v docker >/dev/null || ! docker compose version >/dev/null 2>&1; then
    apt-get update
    apt-get install -y docker.io docker-compose-v2
fi
if ! command -v curl >/dev/null; then
    apt-get update
    apt-get install -y ca-certificates curl
fi
systemctl enable --now docker
install -d -m 755 "$DIR" "$DIR/deploy" "$DIR/images" "$DIR/data"
cd "$DIR"
exec 9>"$DIR/.update.lock"
flock 9
staging=$(mktemp -d "$DIR/.install.XXXXXX")
trap 'rm -rf "$staging"' EXIT
mkdir "$staging/deploy"
files=(docker-compose.yml .env.example deploy/cyccloner-update.sh
       deploy/cyccloner-update.service deploy/cyccloner-update.timer deploy/install-server.sh)
for file in "${files[@]}"; do
    curl --fail --silent --show-error --location --connect-timeout 10 --max-time 30 \
        "$BASE/$file" -o "$staging/$file"
    [ -s "$staging/$file" ] || exit 1
done
for script in "$staging"/deploy/*.sh; do bash -n "$script"; done
if [ ! -f .env ]; then
    password="${CYC_PASSWORD:-}"
    if [ -z "$password" ]; then
        read -r -s -p 'Hasło panelu (login admin): ' password </dev/tty
        echo
    fi
    [ -n "$password" ] || { echo 'Hasło nie może być puste.' >&2; exit 1; }
    # Quote literal values for Compose dotenv, including $, quotes and backslashes.
    dotenv() {
        local value=$1
        [[ "$value" != *$'\n'* && "$value" != *$'\r'* ]] || {
            echo 'Wartość .env nie może zawierać nowej linii.' >&2; return 1;
        }
        value=${value//\\/\\\\}
        value=${value//\"/\\\"}
        value=${value//\$/\$\$}
        printf '"%s"' "$value"
    }
    cp "$staging/.env.example" "$staging/.env"
    chmod 600 "$staging/.env"
    # Append overrides; Compose uses the last occurrence. Never source .env in Bash.
    {
        printf '\nCYC_PASSWORD='; dotenv "$password"; printf '\n'
        printf 'CYC_SECRET=%s\n' "$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')"
        printf 'CYC_STATION='; dotenv "${CYC_STATION:-$(hostname)}"; printf '\n'
        printf 'SENTRY_DSN='; dotenv "${SENTRY_DSN:-}"; printf '\n'
        printf 'SENTRY_ENVIRONMENT='; dotenv "${SENTRY_ENVIRONMENT:-production}"; printf '\n'
    } >> "$staging/.env"
    env_file="$staging/.env"
else
    env_file="$DIR/.env"
fi
docker compose --env-file "$env_file" --project-directory "$DIR" \
    -f "$staging/docker-compose.yml" config -q
# Przy ponownej instalacji nie przerywaj aktywnej stacji.
if [ -n "$(docker compose -f "$staging/docker-compose.yml" --env-file "$env_file" \
    --project-directory "$DIR" ps --status running --quiet cyccloner)" ]; then
    echo 'Stacja już działa; zachowuję konfigurację. Aktualizacje obsłuży timer.'
else
    for file in "${files[@]}"; do
        if ! cmp -s "$file" "$staging/$file"; then
            mv "$staging/$file" "$file"
        fi
    done
    if [ ! -f .env ]; then mv "$staging/.env" .env; fi
fi
chmod 600 .env
chmod 755 deploy/*.sh
install -m 644 deploy/cyccloner-update.service deploy/cyccloner-update.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now cyccloner-update.timer
# Up an unchanged running service is harmless, but leave all restarts to the busy-aware timer.
if [ -z "$(docker compose ps --status running --quiet cyccloner)" ]; then
    docker compose pull
    docker compose up -d --no-build
fi
echo 'Panel działa na porcie CYC_PORT (domyślnie 8080). Konfiguracja: /opt/cyccloner/.env'

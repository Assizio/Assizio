#!/bin/sh
# Assizio installer: one command from an unpacked release to a running register.
#
#   ./install.sh --admin-email you@example.org
#
# 1. Writes .env (mode 600) with new random values for SECRET_KEY, ENCRYPTION_KEY, the
#    PostgreSQL superuser password, the app's database password and the first admin's
#    password. An existing .env is never changed or replaced.
# 2. Builds the image and starts the app and its PostgreSQL 18 database with Docker Compose,
#    waiting until both report healthy.
# 3. Prints the version check and, on the first install only, the first admin's password.
#
# Safe to run again: it keeps .env and only starts whatever is not running. The empty file .env.first-install marks an
# install that has not reached step 3 yet, so running it again finishes the job: the demo data and the password included.
# Secrets are generated inside this script and written straight to .env; none is passed
# on a command line. Needs Docker Engine 28.0.0 or later with the Compose plugin: before 28.0.0,
# a port published on 127.0.0.1 could be reached from other machines on the same network.

set -eu

usage() {
    cat <<'EOF'
Usage: ./install.sh [options]

  --admin-email ADDRESS  Email address of the first admin (asked for if not given).
  --port N               Host port for the app (default 8000).
  --bind ADDRESS         Host address to publish on (default 127.0.0.1, reverse proxy
                         on the same host). Use 0.0.0.0 only behind a firewall.
  --plain-http           Test machine without TLS: the session cookie is not marked
                         Secure and no HSTS header is sent. Never use in production.
  --demo                 Seed the register with Harbourside Logistics demo data on first
                         install (for local evaluation only; never use in production).
  --env-only             Write .env and stop; start nothing.
  -h, --help             Show this help.

Options only apply when .env is first written; after that, edit .env instead.
EOF
}

say() { printf '%s\n' "$*"; }
die() { printf 'install.sh: %s\n' "$*" >&2; exit 1; }
NEWLINE='
'

cd "$(dirname "$0")"
[ -f compose.yaml ] || die "run this from the unpacked release (compose.yaml not found)"

ADMIN_EMAIL=""
APP_PORT=8000
APP_BIND=127.0.0.1
HTTPS_ONLY=true
DEMO_MODE=false
ENV_ONLY=false
while [ $# -gt 0 ]; do
    case "$1" in
        --admin-email) [ $# -ge 2 ] || die "--admin-email needs a value"; ADMIN_EMAIL=$2; shift 2 ;;
        --admin-email=*) ADMIN_EMAIL=${1#*=}; shift ;;
        --port) [ $# -ge 2 ] || die "--port needs a value"; APP_PORT=$2; shift 2 ;;
        --port=*) APP_PORT=${1#*=}; shift ;;
        --bind) [ $# -ge 2 ] || die "--bind needs a value"; APP_BIND=$2; shift 2 ;;
        --bind=*) APP_BIND=${1#*=}; shift ;;
        --plain-http) HTTPS_ONLY=false; shift ;;
        --demo) DEMO_MODE=true; shift ;;
        --env-only) ENV_ONLY=true; shift ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; die "unknown option: $1" ;;
    esac
done

# Random values from the kernel's generator. Letters and digits only for passwords, so they
# can go into DATABASE_URL unencoded and need no quoting in .env.
random_alnum() {
    LC_ALL=C tr -dc 'A-Za-z0-9' < /dev/urandom | fold -w "$1" | head -n 1 | tr -d '\n'
}
# Fernet key: 32 random bytes, URL-safe base64 (44 characters ending in "=").
fernet_key() {
    dd if=/dev/urandom bs=32 count=1 2>/dev/null | base64 | tr '+/' '-_' | tr -d '\n'
}

# Value of KEY in .env, without printing it.
env_value() {
    sed -n "s/^$1=//p" .env | tail -n 1
}

check_length() {
    # $1 name, $2 value, $3 expected length
    [ "${#2}" -eq "$3" ] || die "could not generate $1 (got ${#2} characters, expected $3)"
}

# True when $1, as "docker version" prints it ("28.0.0", "29.1.3+dfsg1"), is Engine 28.0.0 or later. A pre-release of
# 28.0.0 itself, and anything that is not a version, is not.
engine_supported() {
    case $1 in 28.0.0-alpha*|28.0.0-beta*|28.0.0-rc*) return 1 ;; esac
    major=${1%%.*}
    case $major in ''|*[!0-9]*) return 1 ;; esac
    [ "$major" -ge 28 ]
}

docker_ok() {
    command -v docker > /dev/null 2>&1 && docker info > /dev/null 2>&1
}

compose_project() {
    # The project name compose.yaml sets, unless COMPOSE_PROJECT_NAME overrides it.
    printf '%s' "${COMPOSE_PROJECT_NAME:-asset-register}"
}

write_env() {
    if [ -z "$ADMIN_EMAIL" ] && [ -t 0 ]; then
        printf 'Email address of the first admin: '
        read -r ADMIN_EMAIL || ADMIN_EMAIL=""
    fi
    [ -n "$ADMIN_EMAIL" ] || die "give the first admin's email address with --admin-email"
    # grep matches line by line, so a value with a line break could pass with one good line and
    # carry a second line into .env; refuse line breaks outright first (2.12.0 review fix).
    for value in "$ADMIN_EMAIL" "$APP_PORT" "$APP_BIND"; do
        case $value in
            *"$NEWLINE"*) die "values must be on one line" ;;
        esac
    done
    # A plain address: no spaces, quotes, $, # or backslashes, which .env would interpret.
    printf '%s' "$ADMIN_EMAIL" | grep -Eq '^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$' \
        || die "not a usable email address: $ADMIN_EMAIL"
    printf '%s' "$APP_PORT" | grep -Eq '^[0-9]{1,5}$' && [ "$APP_PORT" -ge 1 ] && [ "$APP_PORT" -le 65535 ] \
        || die "--port must be a number from 1 to 65535"
    printf '%s' "$APP_BIND" | grep -Eq '^[0-9A-Fa-f.:]+$' || die "--bind must be an IP address"

    # A database volume without its .env cannot be opened: its passwords were in the old .env.
    if docker_ok; then
        if docker volume inspect "$(compose_project)_pgdata" > /dev/null 2>&1; then
            die "the database volume $(compose_project)_pgdata already exists but .env is missing.
Restore .env from your password vault (new passwords would not match the database).
To start again with an empty register instead, remove the volume first:
  docker compose down && docker volume rm $(compose_project)_pgdata $(compose_project)_appdata"
        fi
    elif [ "$ENV_ONLY" = true ]; then
        say "Note: Docker is not reachable, so the check for an existing database volume was skipped."
    fi

    secret_key=$(random_alnum 64);        check_length SECRET_KEY "$secret_key" 64
    encryption_key=$(fernet_key);         check_length ENCRYPTION_KEY "$encryption_key" 44
    postgres_password=$(random_alnum 40); check_length POSTGRES_PASSWORD "$postgres_password" 40
    app_db_password=$(random_alnum 40);   check_length APP_DB_PASSWORD "$app_db_password" 40
    admin_password=$(random_alnum 20);    check_length BOOTSTRAP_ADMIN_PASSWORD "$admin_password" 20

    umask 077
    tmp=$(mktemp .env.XXXXXX)
    trap 'rm -f "$tmp"' EXIT
    {
        printf '# Assizio settings, written by install.sh on %s.\n' "$(date -u +%Y-%m-%d)"
        printf '# Keep this file at mode 600 and keep a copy in your password vault.\n'
        printf '# Never replace these values: a new ENCRYPTION_KEY makes stored connector secrets\n'
        printf '# unreadable, and new database passwords no longer match the database volume.\n'
        printf '# Settings: docs/DEPLOY.md. After editing, run: docker compose up -d\n\n'
        printf '# Starts the bundled PostgreSQL. Remove this line when DATABASE_URL points at your own server.\n'
        printf 'COMPOSE_PROFILES=bundled-db\n'
        printf '# DATABASE_URL=postgresql://asset_register:PASSWORD@your-db-host:5432/asset_register\n\n'
        printf 'SECRET_KEY=%s\n' "$secret_key"
        printf 'ENCRYPTION_KEY=%s\n' "$encryption_key"
        printf 'POSTGRES_PASSWORD=%s\n' "$postgres_password"
        printf 'APP_DB_USER=asset_register\n'
        printf 'APP_DB_NAME=asset_register\n'
        printf 'APP_DB_PASSWORD=%s\n\n' "$app_db_password"
        printf '# Used once, to create the first admin while there are no users. After you have\n'
        printf '# signed in and changed the password, delete the password line.\n'
        printf 'BOOTSTRAP_ADMIN_EMAIL=%s\n' "$ADMIN_EMAIL"
        printf 'BOOTSTRAP_ADMIN_PASSWORD=%s\n\n' "$admin_password"
        printf 'SESSION_HTTPS_ONLY=%s\n' "$HTTPS_ONLY"
        printf 'APP_BIND=%s\n' "$APP_BIND"
        printf 'APP_PORT=%s\n' "$APP_PORT"
        printf '# Reverse proxy (docs/DEPLOY.md, "Reverse proxy and TLS"). A proxy on this host reaches the\n'
        printf '# app through the frontend network gateway, 172.30.80.1, which is trusted by default.\n'
        printf '# Set FORWARDED_ALLOW_IPS only for a proxy somewhere else, and FRONTEND_SUBNET and\n'
        printf '# FRONTEND_GATEWAY only if 172.30.80.0/24 is already used on this host.\n'
        case $APP_BIND in
            127.*|::1)
                printf '# FORWARDED_ALLOW_IPS=\n' ;;
            *)
                # Published beyond loopback: Docker's port forwarding makes every direct client arrive from the
                # gateway, so trusting it would let anyone forge X-Forwarded-For. Trust the proxy's address only.
                printf '# --bind %s publishes the port beyond this host, so the frontend gateway is not trusted (any\n' "$APP_BIND"
                printf '# client could forge X-Forwarded-For through it). Add your proxy'"'"'s address, then restart.\n'
                printf 'FORWARDED_ALLOW_IPS=127.0.0.1,::1\n' ;;
        esac
        printf '# FRONTEND_SUBNET=172.30.80.0/24\n'
        printf '# FRONTEND_GATEWAY=172.30.80.1\n'
    } > "$tmp"
    chmod 600 "$tmp"
    # Before .env, so an install stopped between the two is still known to be the first. Settings written with
    # --env-only never lead to the password being shown, so a marker left by an earlier install goes.
    if [ "$ENV_ONLY" = true ]; then rm -f "$PENDING"; else : > "$PENDING"; fi
    # ln fails if .env appeared in the meantime, so an existing file is never replaced.
    ln "$tmp" .env 2> /dev/null || die ".env already exists; it was left unchanged"
    rm -f "$tmp"
    trap - EXIT
    unset secret_key encryption_key postgres_password app_db_password admin_password
    say "Wrote .env (mode 600) with new random keys and passwords."
    say "Copy .env into your password vault now: without it the database cannot be opened."
}

PENDING=.env.first-install
if [ -e .env ] || [ -L .env ]; then
    say "Keeping the existing .env (install.sh never changes or replaces it)."
    for key in SECRET_KEY ENCRYPTION_KEY; do
        [ -n "$(env_value "$key")" ] || die ".env has no $key; restore it from your password vault"
    done
    if [ -z "$(env_value DATABASE_URL)" ]; then
        for key in POSTGRES_PASSWORD APP_DB_PASSWORD; do
            [ -n "$(env_value "$key")" ] || die ".env has no $key and no DATABASE_URL; restore it from your password vault"
        done
    fi
    # shellcheck disable=SC2012  # ls is the portable way to read the mode (stat differs by OS)
    perms=$(ls -l .env | cut -c1-10)
    if [ "$perms" != "-rw-------" ]; then
        chmod 600 .env
        say "Set .env to mode 600 (it was $perms)."
    fi
else
    write_env
fi

[ "$ENV_ONLY" = true ] && { say "Stopping here (--env-only)."; exit 0; }

command -v docker > /dev/null 2>&1 || die "docker is not installed (https://docs.docker.com/engine/install/)"
docker info > /dev/null 2>&1 || die "cannot reach the Docker daemon (is it running, and may this user use it?)"
engine=$(docker version --format '{{.Server.Version}}' 2> /dev/null) || engine=""
engine_supported "$engine" || die "Docker Engine 28.0.0 or later is needed, and this host runs ${engine:-an unknown version}.
Older versions can expose a port published on 127.0.0.1 to other machines on the same network.
Upgrade Docker (https://docs.docker.com/engine/install/), then run this again."
docker compose version > /dev/null 2>&1 || die "the Docker Compose plugin is missing (https://docs.docker.com/compose/install/linux/)"

say "Building the image and starting the register (the first run downloads python:3.13-slim and postgres:18)."
if ! docker compose up -d --build --wait --wait-timeout 300; then
    say ""
    say "The register did not report healthy within five minutes. Current state:"
    docker compose ps || true
    say "Recent log lines:"
    docker compose logs --tail 40 || true
    die "start-up failed; see docs/DEPLOY.md, \"Health checks and logs\". Once the cause is fixed, run this again."
fi

say ""
docker compose exec -T app python -m app.cli version || die "the version check failed"

FIRST_INSTALL=false
if [ -e "$PENDING" ]; then
    FIRST_INSTALL=true
fi

if [ "$DEMO_MODE" = true ] && [ "$FIRST_INSTALL" = true ]; then
    say ""
    say "Loading Harbourside Logistics demo data..."
    docker compose exec -T app python -m app.cli demo-data load || die "the Harbourside demo data was not loaded; the reason is above. A load that fails keeps nothing.
Run ./install.sh --demo to try again, or ./install.sh to go on without the demo.
Either one prints the first admin's password when it finishes."
fi

bind=$(env_value APP_BIND); port=$(env_value APP_PORT)
say ""
say "The register is running at http://${bind:-127.0.0.1}:${port:-8000}/ (publish it through your reverse proxy over https)."
if [ "$FIRST_INSTALL" = true ] && [ -n "$(env_value BOOTSTRAP_ADMIN_PASSWORD)" ]; then
    say ""
    say "First admin: $(env_value BOOTSTRAP_ADMIN_EMAIL)"
    say "Password:    $(env_value BOOTSTRAP_ADMIN_PASSWORD)"
    say "This is the only time install.sh shows it. Sign in, change it under Account, then"
    say "delete the BOOTSTRAP_ADMIN_PASSWORD line from .env and run: docker compose up -d"
elif [ -n "$(env_value BOOTSTRAP_ADMIN_PASSWORD)" ]; then
    say "Reminder: .env still holds BOOTSTRAP_ADMIN_PASSWORD. Once the admin password has been"
    say "changed, delete that line and run: docker compose up -d"
fi
rm -f "$PENDING"

"""One-step installation bundle (2.1.0): compose.yaml, install.sh and the database set-up script.

The bundle cannot be run here (no Docker daemon), so these tests pin the properties that keep it
safe: the database is never published and has no route out, the app never receives the
superuser password, install.sh never replaces an existing .env and never puts a secret on a
command line or in its output (except the first admin's password, shown once), and the set-up
SQL creates a login that owns its database without being a superuser.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import psycopg
import pytest
import yaml
from cryptography.fernet import Fernet

from app import __version__

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ROOT / "compose.yaml"
INSTALL = ROOT / "install.sh"
SQL = ROOT / "deploy" / "postgres" / "create-app-database.sql"
INITDB = ROOT / "deploy" / "postgres" / "initdb" / "10-create-app-database.sh"
ENV_EXAMPLE = ROOT / "env.example"
# The Exchange worker is a commercial part: the public Core export holds neither worker/ nor what these files say about it.
EXCHANGE = (ROOT / "worker" / "exchange").is_dir()
needs_exchange = pytest.mark.skipif(not EXCHANGE, reason="The Exchange worker is not part of the public Core export")
SECRET_KEYS = ("SECRET_KEY", "ENCRYPTION_KEY", "POSTGRES_PASSWORD", "APP_DB_PASSWORD", "BOOTSTRAP_ADMIN_PASSWORD")


@pytest.fixture(scope="module")
def compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text())


# ------------------------------------------------------------------------------ compose.yaml
def test_db_is_postgres_18_with_its_volume_at_the_18_data_path(compose):
    db = compose["services"]["db"]
    assert re.fullmatch(r"postgres:18@sha256:[0-9a-f]{64}", db["image"])  # pinned by digest (#407)
    assert "pgdata:/var/lib/postgresql" in db["volumes"]
    assert "pgdata" in compose["volumes"]


def test_db_publishes_no_port_and_sits_only_on_the_internal_network(compose):
    db = compose["services"]["db"]
    assert "ports" not in db and "expose" not in db
    assert db["networks"] == ["backend"]
    assert compose["networks"]["backend"]["internal"] is True
    # The app needs a route out (connectors), so it is on a second, ordinary network as well.
    assert compose["services"]["app"]["networks"] == ["frontend", "backend", *(["worker"] if EXCHANGE else [])]
    assert not compose["networks"]["frontend"].get("internal")


@needs_exchange
def test_exchange_worker_shares_a_network_with_the_app_but_not_with_the_database(compose):
    """#354: a compromised worker must not reach db:5432."""
    worker = compose["services"]["exchange-worker"]
    assert worker["profiles"] == ["exchange"]
    assert "backend" not in worker["networks"]
    assert set(worker["networks"]) == {"worker", "frontend"}  # frontend is its way out to Microsoft 365
    assert "worker" in compose["services"]["app"]["networks"]
    assert compose["networks"]["worker"]["internal"] is True
    assert not set(worker["networks"]) & set(compose["services"]["db"]["networks"])


def test_db_health_check_uses_tcp_so_first_start_scripts_finish_first(compose):
    test = compose["services"]["db"]["healthcheck"]["test"]
    assert test[0] == "CMD-SHELL"
    assert "pg_isready -h 127.0.0.1 -p 5432" in test[1]
    # $$ so Compose leaves the container's own variables alone.
    assert "$${ASSET_REGISTER_DB_USER}" in test[1] and "$${ASSET_REGISTER_DB_NAME}" in test[1]


def test_app_waits_for_a_healthy_database_but_can_run_without_the_bundled_one(compose):
    dep = compose["services"]["app"]["depends_on"]["db"]
    assert dep == {"condition": "service_healthy", "restart": True, "required": False}
    assert compose["services"]["db"]["profiles"] == ["bundled-db"]


def test_app_gets_no_superuser_password_and_refuses_to_start_without_its_secrets(compose):
    env = compose["services"]["app"]["environment"]
    assert "POSTGRES_PASSWORD" not in env
    assert "env_file" not in compose["services"]["app"]
    for key in ("SECRET_KEY", "ENCRYPTION_KEY"):
        assert env[key] == "${%s:?.env is missing or incomplete; run ./install.sh}" % key
    url = env["DATABASE_URL"]
    assert url.startswith("${DATABASE_URL:-postgresql://")
    assert "${APP_DB_PASSWORD:?" in url and "@db:5432/" in url


def test_app_is_published_on_loopback_by_default_and_restarts(compose):
    app = compose["services"]["app"]
    assert app["ports"] == ["${APP_BIND:-127.0.0.1}:${APP_PORT:-8000}:8000"]
    assert app["restart"] == "unless-stopped"
    assert compose["services"]["db"]["restart"] == "unless-stopped"


def test_app_container_drops_capabilities(compose):
    app = compose["services"]["app"]
    assert app["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in app["security_opt"]


def test_image_tag_defaults_to_this_release(compose):
    images = {name: service["image"] for name, service in compose["services"].items() if "build" in service}
    register = "${ASSIZIO_IMAGE:-${ASSET_REGISTER_IMAGE:-ghcr.io/assizio/assizio-core}}:${ASSIZIO_TAG:-${ASSET_REGISTER_TAG:-%s}}" % __version__
    exchange = "${EXCHANGE_WORKER_IMAGE:-assizio.azurecr.io/assizio-exchange-worker}:${ASSIZIO_TAG:-${ASSET_REGISTER_TAG:-%s}}" % __version__
    assert images == {"app": register, "worker": register, **({"exchange-worker": exchange} if EXCHANGE else {})}
    assert compose["name"] == "asset-register"


def test_compose_wires_proxy_and_ca_vars_safely_without_breaking_tls_or_healthchecks(compose):
    env = compose["services"]["app"]["environment"]
    # Passthrough (None) ensures unset vars are omitted instead of injecting SSL_CERT_FILE="" (which empties OpenSSL trust).
    assert "HTTP_PROXY" in env and env["HTTP_PROXY"] is None
    assert "HTTPS_PROXY" in env and env["HTTPS_PROXY"] is None
    assert "SSL_CERT_FILE" in env and env["SSL_CERT_FILE"] is None
    # NO_PROXY always keeps internal loopback and compose service hosts bypassed.
    assert env["NO_PROXY"] == "${NO_PROXY:+${NO_PROXY},}localhost,127.0.0.1,db,app"
    # Healthcheck explicitly disables urllib's environment proxy handler.
    health_cmd = " ".join(compose["services"]["app"]["healthcheck"]["test"])
    assert "ProxyHandler({})" in health_cmd
    if EXCHANGE:
        ex_env = compose["services"]["exchange-worker"]["environment"]
        assert "SSL_CERT_FILE" in ex_env and ex_env["SSL_CERT_FILE"] is None
        assert ex_env["NO_PROXY"] == "${NO_PROXY:+${NO_PROXY},}localhost,127.0.0.1,db,app"
        ps1 = (ROOT / "worker" / "exchange" / "Read-Permissions.ps1").read_text(encoding="utf-8")
        assert ps1.count("-NoProxy") >= 3


def test_every_service_builds_from_a_folder_that_ships_and_uses_a_network_that_exists(compose):
    """#1004: the public compose.yaml named worker/exchange, which the public repository does not hold."""
    for name, service in compose["services"].items():
        assert "build" not in service or (ROOT / service["build"] / "Dockerfile").is_file(), name
        assert set(service["networks"]) <= set(compose["networks"]), name
    assert set(compose["networks"]) == {n for service in compose["services"].values() for n in service["networks"]}


@pytest.mark.parametrize("path", [COMPOSE, INSTALL, ENV_EXAMPLE], ids=lambda p: p.name)
def test_every_guide_the_installation_files_name_exists(path):
    text = path.read_text(encoding="utf-8")
    if EXCHANGE:  # what the public export leaves out may name internal documents
        from dev.oss_export import strip_commercial_blocks

        text = strip_commercial_blocks(text, path.name)
    named = set(re.findall(r"docs/[\w./-]+\.md", text))
    assert named == {"docs/DEPLOY.md"}  # the one installation guide that ships with every edition
    headings = re.findall(r"^#+ (.+)$", (ROOT / "docs" / "DEPLOY.md").read_text(encoding="utf-8"), re.M)
    for section in re.findall(r'docs/DEPLOY\.md, \\?"([^"\\]+)', text):
        assert section in headings, section


def test_first_start_script_reads_the_sql_where_compose_mounts_it(compose):
    volumes = compose["services"]["db"]["volumes"]
    assert "./deploy/postgres/initdb:/docker-entrypoint-initdb.d:ro" in volumes
    assert "./deploy/postgres/create-app-database.sql:/opt/asset-register/create-app-database.sql:ro" in volumes
    script = INITDB.read_text()
    assert "-f /opt/asset-register/create-app-database.sql" in script
    # The image sources a non-executable .sh, so the script must not change shell options or exit.
    code = [line for line in script.splitlines()[1:] if line.strip() and not line.lstrip().startswith("#")]
    assert code and not any(re.search(r"\b(set|exit)\b", line) for line in code)
    assert os.access(INITDB, os.X_OK)


def test_dockerfile_runs_as_a_neutral_unprivileged_user():
    text = (ROOT / "Dockerfile").read_text()
    assert "useradd --system --uid 10001" in text and "USER assetreg" in text


def test_build_context_leaves_out_env_files_and_dumps():
    ignored = (ROOT / ".dockerignore").read_text().split()
    for pattern in (".env", ".env.*", "*.dump"):
        assert pattern in ignored


@pytest.mark.parametrize("path", ["compose.yaml", "install.sh", "Dockerfile", "docs/DEPLOY.md",
                                  "docs/FIRST-INSTALL-CHECKLIST.md", "deploy/postgres/create-app-database.sql",
                                  "deploy/postgres/initdb/10-create-app-database.sh"])
def test_installation_files_are_neutral(path):
    target = ROOT / path
    if path == "docs/FIRST-INSTALL-CHECKLIST.md" and not target.is_file():
        pytest.skip("Internal checklist is not part of the public Core export")
    text = target.read_text()
    assert not re.search(r"\bBytes\b", text)  # the brand, not the unit


# ------------------------------------------------------------------------------ install.sh
FAKE_DOCKER = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_DOCKER_LOG"
case "$1" in
  info) exit "${FAKE_DOCKER_INFO:-1}" ;;
  version) echo "$FAKE_DOCKER_ENGINE" ;;
  volume) exit "${FAKE_DOCKER_VOLUME:-1}" ;;
  compose)
    case "$2" in
      version) echo "Docker Compose version v5.8.0" ;;
      exec)
        case "$*" in *"demo-data load") [ -z "${FAKE_DEMO_FAILS:-}" ] || exit 1 ;; esac
        echo "app 2.1.0; database schema 0007; this build expects 0007" ;;
    esac ;;
esac
exit 0
"""


class Bundle:
    """A copy of the release files in a temporary folder, with a fake docker on PATH."""

    def __init__(self, root: Path) -> None:
        self.dir = root / "release"
        self.dir.mkdir(parents=True)
        shutil.copy(COMPOSE, self.dir / "compose.yaml")
        shutil.copy(INSTALL, self.dir / "install.sh")
        # The fake docker must be executable; some hosts mount the temp folder noexec.
        cache = ROOT / ".pytest_cache"
        cache.mkdir(exist_ok=True)
        self.bin_dir = bin_dir = Path(tempfile.mkdtemp(prefix="bundle-bin-", dir=cache))
        fake = bin_dir / "docker"
        fake.write_text(FAKE_DOCKER)
        fake.chmod(0o755)
        self.log = root / "docker-calls.log"
        self.env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "FAKE_DOCKER_LOG": str(self.log), "LC_ALL": "C"}

    @property
    def env_file(self) -> Path:
        return self.dir / ".env"

    def run(self, *args: str, docker_up: bool = False, volume_exists: bool = False, engine: str = "28.0.0",
            demo_fails: bool = False) -> subprocess.CompletedProcess:
        env = dict(self.env, FAKE_DOCKER_INFO="0" if docker_up else "1",
                   FAKE_DOCKER_VOLUME="0" if volume_exists else "1", FAKE_DOCKER_ENGINE=engine,
                   FAKE_DEMO_FAILS="1" if demo_fails else "")
        return subprocess.run(["sh", str(self.dir / "install.sh"), *args], cwd=self.dir, env=env,
                              stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)

    def values(self) -> dict[str, str]:
        out = {}
        for line in self.env_file.read_text().splitlines():
            if line and not line.startswith("#"):
                key, value = line.split("=", 1)
                out[key] = value
        return out

    def docker_calls(self) -> str:
        return self.log.read_text() if self.log.exists() else ""


@pytest.fixture
def make_bundle(tmp_path):
    made: list[Bundle] = []

    def make(name: str = "one") -> Bundle:
        made.append(Bundle(tmp_path / name))
        return made[-1]

    yield make
    for b in made:
        shutil.rmtree(b.bin_dir, ignore_errors=True)


@pytest.fixture
def bundle(make_bundle) -> Bundle:
    return make_bundle()


def test_install_writes_env_at_mode_600_with_url_safe_secrets(bundle):
    result = bundle.run("--env-only", "--admin-email", "admin@example.test")
    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE(bundle.env_file.stat().st_mode) == 0o600
    values = bundle.values()
    assert values["COMPOSE_PROFILES"] == "bundled-db"
    assert values["BOOTSTRAP_ADMIN_EMAIL"] == "admin@example.test"
    assert values["SESSION_HTTPS_ONLY"] == "true"
    assert (values["APP_BIND"], values["APP_PORT"]) == ("127.0.0.1", "8000")
    assert (values["APP_DB_USER"], values["APP_DB_NAME"]) == ("asset_register", "asset_register")
    for key, length in (("SECRET_KEY", 64), ("POSTGRES_PASSWORD", 40), ("APP_DB_PASSWORD", 40),
                        ("BOOTSTRAP_ADMIN_PASSWORD", 20)):
        assert re.fullmatch(r"[A-Za-z0-9]{%d}" % length, values[key]), key
    # The Exchange worker's token (#486): 64 characters, written commented out so the worker stays off until wanted.
    assert "EXCHANGE_WORKER_TOKEN" not in values
    tokens = re.findall(r"^# EXCHANGE_WORKER_TOKEN=([A-Za-z0-9]{64})$", bundle.env_file.read_text(), re.M)
    assert len(tokens) == (1 if EXCHANGE else 0) and not set(tokens) & set(values.values())
    assert EXCHANGE or "exchange" not in bundle.env_file.read_text().lower()
    box = Fernet(values["ENCRYPTION_KEY"].encode())
    assert box.decrypt(box.encrypt(b"x")) == b"x"
    assert len({values[k] for k in SECRET_KEYS}) == len(SECRET_KEYS)
    assert not list(bundle.dir.glob(".env.*"))  # no temporary file left behind


def test_install_options_reach_env(bundle):
    result = bundle.run("--env-only", "--admin-email=ops@example.org", "--plain-http", "--port", "8443", "--bind", "0.0.0.0")
    assert result.returncode == 0, result.stderr
    values = bundle.values()
    assert values["SESSION_HTTPS_ONLY"] == "false"
    assert (values["APP_BIND"], values["APP_PORT"]) == ("0.0.0.0", "8443")


def test_a_loopback_bind_leaves_the_frontend_gateway_trusted(bundle):
    assert bundle.run("--env-only", "--admin-email=ops@example.org", "--bind", "127.0.0.1").returncode == 0
    assert "FORWARDED_ALLOW_IPS" not in bundle.values()  # compose's default trusts loopback and the gateway


@pytest.mark.parametrize("address", ["0.0.0.0", "192.168.1.10", "::"])
def test_a_public_bind_does_not_trust_the_frontend_gateway(bundle, address):
    """#353: through Docker's port forwarding every direct client arrives from the gateway, so a published port must
    not trust it, or anyone could forge X-Forwarded-For."""
    result = bundle.run("--env-only", "--admin-email=ops@example.org", "--bind", address)
    assert result.returncode == 0, result.stderr
    assert bundle.values()["FORWARDED_ALLOW_IPS"] == "127.0.0.1,::1"


def test_two_installs_get_different_secrets(make_bundle):
    first, second = make_bundle("a"), make_bundle("b")
    for b in (first, second):
        assert b.run("--env-only", "--admin-email", "admin@example.test").returncode == 0
    a, b = first.values(), second.values()
    assert all(a[k] != b[k] for k in SECRET_KEYS)


def test_install_keeps_an_existing_env_byte_for_byte(bundle):
    assert bundle.run("--env-only", "--admin-email", "admin@example.test").returncode == 0
    before = hashlib.sha256(bundle.env_file.read_bytes()).hexdigest()
    bundle.env_file.chmod(0o644)
    result = bundle.run("--env-only", "--admin-email", "someone@example.org", "--plain-http", "--port", "9000")
    assert result.returncode == 0, result.stderr
    assert "Keeping the existing .env" in result.stdout
    assert hashlib.sha256(bundle.env_file.read_bytes()).hexdigest() == before
    assert stat.S_IMODE(bundle.env_file.stat().st_mode) == 0o600


def test_install_refuses_an_incomplete_env_and_leaves_it_alone(bundle):
    bundle.env_file.write_text("SECRET_KEY=abc\n")
    bundle.env_file.chmod(0o600)
    result = bundle.run("--env-only")
    assert result.returncode != 0
    assert "has no ENCRYPTION_KEY" in result.stderr
    assert bundle.env_file.read_text() == "SECRET_KEY=abc\n"


@pytest.mark.parametrize("args, message", [
    ((), "give the first admin's email address"),
    (("--admin-email", "not an address"), "not a usable email address"),
    (("--admin-email", "a$b@example.org"), "not a usable email address"),
    (("--admin-email", "admin@example.test", "--port", "99999"), "--port must be"),
    (("--admin-email", "admin@example.test", "--bind", "localhost; rm"), "--bind must be"),
    (("--nonsense",), "unknown option"),
])
def test_install_refuses_bad_input_without_writing_anything(bundle, args, message):
    result = bundle.run("--env-only", *args)
    assert result.returncode != 0
    assert message in result.stderr
    assert not bundle.env_file.exists()
    assert not list(bundle.dir.glob(".env*"))


def test_install_refuses_new_passwords_for_an_existing_database_volume(bundle):
    result = bundle.run("--env-only", "--admin-email", "admin@example.test", docker_up=True, volume_exists=True)
    assert result.returncode != 0
    assert "asset-register_pgdata already exists but .env is missing" in result.stderr
    assert not bundle.env_file.exists()


def test_env_only_starts_nothing(bundle):
    assert bundle.run("--env-only", "--admin-email", "admin@example.test", docker_up=True).returncode == 0
    assert "compose up" not in bundle.docker_calls()


def test_full_install_waits_for_health_checks_version_and_shows_the_admin_password_once(bundle):
    result = bundle.run("--admin-email", "admin@example.test", docker_up=True)
    assert result.returncode == 0, result.stderr
    calls = bundle.docker_calls().splitlines()
    assert "compose up -d --build --wait --wait-timeout 300" in calls
    assert "compose exec -T app python -m app.cli version" in calls
    values = bundle.values()
    assert result.stdout.count(values["BOOTSTRAP_ADMIN_PASSWORD"]) == 1
    assert "This is the only time install.sh shows it" in result.stdout
    # No secret on any docker command line, and no other secret in the output.
    for key in SECRET_KEYS:
        assert values[key] not in bundle.docker_calls()
        if key != "BOOTSTRAP_ADMIN_PASSWORD":
            assert values[key] not in result.stdout + result.stderr

    again = bundle.run(docker_up=True)
    assert again.returncode == 0, again.stderr
    assert values["BOOTSTRAP_ADMIN_PASSWORD"] not in again.stdout + again.stderr
    assert "still holds BOOTSTRAP_ADMIN_PASSWORD" in again.stdout


def test_full_install_stops_when_docker_is_not_running(bundle):
    result = bundle.run("--admin-email", "admin@example.test")
    assert result.returncode != 0
    assert "cannot reach the Docker daemon" in result.stderr
    assert bundle.env_file.exists()  # written first, kept for the next attempt


def test_install_demo_seeds_harbourside_only_on_first_install(bundle):
    first = bundle.run("--admin-email", "admin@example.test", "--plain-http", "--demo", docker_up=True)
    assert first.returncode == 0, first.stderr
    assert "compose exec -T app python -m app.cli demo-data load" in bundle.docker_calls().splitlines()

    bundle.log.write_text("")
    second = bundle.run("--demo", docker_up=True)
    assert second.returncode == 0, second.stderr
    assert "demo-data load" not in bundle.docker_calls()


def test_a_failed_demo_can_be_tried_again_and_the_password_is_still_shown_once(bundle):
    """#1004: the second run found .env, took the install for finished, and showed neither the demo nor the password."""
    failed = bundle.run("--admin-email", "admin@example.test", "--demo", docker_up=True, demo_fails=True)
    password = bundle.values()["BOOTSTRAP_ADMIN_PASSWORD"]
    assert failed.returncode != 0 and "./install.sh --demo to try again" in failed.stderr
    assert password not in failed.stdout + failed.stderr

    bundle.log.write_text("")
    again = bundle.run("--demo", docker_up=True)
    assert again.returncode == 0, again.stderr
    assert "compose exec -T app python -m app.cli demo-data load" in bundle.docker_calls().splitlines()
    assert again.stdout.count(password) == 1

    bundle.log.write_text("")
    third = bundle.run("--demo", docker_up=True)
    assert third.returncode == 0 and password not in third.stdout and "demo-data load" not in bundle.docker_calls()
    assert not list(bundle.dir.glob(".env.*"))


def test_after_a_failed_demo_the_install_can_go_on_without_it(bundle):
    assert bundle.run("--admin-email", "admin@example.test", "--demo", docker_up=True, demo_fails=True).returncode != 0
    result = bundle.run(docker_up=True, demo_fails=True)
    assert result.returncode == 0, result.stderr
    assert bundle.values()["BOOTSTRAP_ADMIN_PASSWORD"] in result.stdout


@pytest.mark.parametrize("earlier_install", [False, True], ids=["new folder", "after a failed install"])
def test_settings_written_with_env_only_never_print_the_password(bundle, earlier_install):
    """dev/instance.sh relies on this to keep the password out of a session's transcript."""
    if earlier_install:
        assert bundle.run("--admin-email", "admin@example.test", "--demo", docker_up=True, demo_fails=True).returncode
        (bundle.dir / ".env").unlink()
    assert bundle.run("--env-only", "--admin-email", "admin@example.test").returncode == 0
    result = bundle.run(docker_up=True)
    assert result.returncode == 0, result.stderr
    assert bundle.values()["BOOTSTRAP_ADMIN_PASSWORD"] not in result.stdout + result.stderr


@pytest.mark.parametrize("engine", ["9.0.0", "25.0.0", "27.5.1", "27.5.1+dfsg4", "28.0.0-rc.1", "", "unknown", "v28.0.0"])
def test_install_refuses_docker_engine_before_28(bundle, engine):
    """Before 28.0.0 a port published on 127.0.0.1 could be reached from the local network."""
    result = bundle.run("--admin-email", "admin@example.test", docker_up=True, engine=engine)
    assert result.returncode != 0
    assert "Docker Engine 28.0.0 or later is needed" in result.stderr
    assert (engine or "an unknown version") in result.stderr
    assert "compose up" not in bundle.docker_calls()


@pytest.mark.parametrize("engine", ["28.0.0", "28.0.0+dfsg1", "28.0.1", "28.5.2-ce", "29.1.3", "100.0.0"])
def test_install_accepts_docker_engine_28_and_later(bundle, engine):
    result = bundle.run("--admin-email", "admin@example.test", docker_up=True, engine=engine)
    assert result.returncode == 0, result.stderr


def test_the_guides_name_the_docker_version_the_installer_asks_for():
    guides = [ROOT / "docs" / "DEPLOY.md", ROOT / "README.md", ROOT / "dev" / "PUBLIC_README.md"]
    named = {path.name: re.findall(r"Docker Engine ([\d.]+\d)", path.read_text(encoding="utf-8")) for path in guides
             if path.is_file()}
    assert named["DEPLOY.md"] == ["28.0.0"]
    assert {version for versions in named.values() for version in versions} == {"28.0.0"}
    assert "Docker Engine 28.0.0 or later" in INSTALL.read_text(encoding="utf-8")


def test_compose_passes_open_core_entitlement_vars_and_env_example_is_safe(compose):
    env = compose["services"]["app"]["environment"]
    assert env["ASSIZIO_LICENCE"] == "${ASSIZIO_LICENCE:-}"
    assert "ENTITLED_MODULES" not in env
    assert "ASSIZIO_LICENCE_PUBLIC_KEY" not in env
    example = (ROOT / "env.example").read_text(encoding="utf-8")
    assert "COMPOSE_PROFILES=bundled-db" in example
    assert "REPLACE_WITH_" in example
    assert "ASSIZIO_LICENCE" in example
    assert "ASSIZIO_IMAGE" in example
    assert "HTTPS_PROXY" in example
    assert "NO_PROXY" in example
    assert "SSL_CERT_FILE" in example
    assert "ENTITLED_MODULES" not in example
    assert "ASSIZIO_LICENCE_PUBLIC_KEY" not in example


# ------------------------------------------------------------------------------ python -m app.cli init-env (Wave 33)
def _parse_env_text(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            out[key] = value
    return out


def test_cli_init_env_writes_mode_600_secrets_without_leaking_or_needing_db(tmp_path: Path, capsys):
    from app import cli

    target = tmp_path / ".env"
    capsys.readouterr()
    rc = cli.main(["init-env", "--admin-email", "ops@example.org", "--output", str(target)])
    assert rc == 0
    captured = capsys.readouterr()
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    text = target.read_text(encoding="utf-8")
    values = _parse_env_text(text)

    assert values["COMPOSE_PROFILES"] == "bundled-db"
    assert values["BOOTSTRAP_ADMIN_EMAIL"] == "ops@example.org"
    assert values["SESSION_HTTPS_ONLY"] == "true"
    assert (values["APP_BIND"], values["APP_PORT"]) == ("127.0.0.1", "8000")
    assert "BOOTSTRAP_DEMO_DATA" not in values
    assert "FORWARDED_ALLOW_IPS" not in values
    for key, length in (("SECRET_KEY", 64), ("POSTGRES_PASSWORD", 40), ("APP_DB_PASSWORD", 40),
                        ("BOOTSTRAP_ADMIN_PASSWORD", 20)):
        assert re.fullmatch(r"[A-Za-z0-9]{%d}" % length, values[key]), key
    box = Fernet(values["ENCRYPTION_KEY"].encode())
    assert box.decrypt(box.encrypt(b"ok")) == b"ok"
    assert len({values[k] for k in SECRET_KEYS}) == len(SECRET_KEYS)
    # Zero secrets ever echoed to stdout or stderr.
    for key in SECRET_KEYS:
        assert values[key] not in captured.out + captured.err
    # Corporate proxy & CA placeholders are included commented out.
    for var in ("HTTP_PROXY=", "HTTPS_PROXY=", "NO_PROXY=", "SSL_CERT_FILE="):
        assert f"# {var}" in text
    assert not list(tmp_path.glob(".*.tmp.*"))


def test_cli_init_env_flags_plain_http_demo_public_bind_and_ipv6(tmp_path: Path, capsys):
    from app import cli

    target = tmp_path / "demo.env"
    rc = cli.main([
        "init-env", "--admin-email", "eval@example.org", "--output", str(target),
        "--plain-http", "--demo", "--port", "8443", "--bind", "0.0.0.0",
    ])
    assert rc == 0
    values = _parse_env_text(target.read_text(encoding="utf-8"))
    assert values["SESSION_HTTPS_ONLY"] == "false"
    assert values["BOOTSTRAP_DEMO_DATA"] == "true"
    assert (values["APP_BIND"], values["APP_PORT"]) == ("0.0.0.0", "8443")
    assert values["FORWARDED_ALLOW_IPS"] == "127.0.0.1,::1"

    v6_loop = tmp_path / "v6-loop.env"
    assert cli.main(["init-env", "--admin-email", "eval@example.org", "--output", str(v6_loop), "--bind", "::1"]) == 0
    v6_vals = _parse_env_text(v6_loop.read_text(encoding="utf-8"))
    assert v6_vals["APP_BIND"] == "[::1]"
    assert "FORWARDED_ALLOW_IPS" not in v6_vals

    v6_any = tmp_path / "v6-any.env"
    assert cli.main(["init-env", "--admin-email", "eval@example.org", "--output", str(v6_any), "--bind", "[::]"]) == 0
    v6_any_vals = _parse_env_text(v6_any.read_text(encoding="utf-8"))
    assert v6_any_vals["APP_BIND"] == "[::]"
    assert v6_any_vals["FORWARDED_ALLOW_IPS"] == "127.0.0.1,::1"


def test_cli_init_env_refuses_overwrite_without_force_and_always_refuses_symlinks(tmp_path: Path, capsys):
    from app import cli

    target = tmp_path / ".env"
    assert cli.main(["init-env", "--admin-email", "first@example.org", "--output", str(target)]) == 0
    original = target.read_bytes()

    capsys.readouterr()
    assert cli.main(["init-env", "--admin-email", "second@example.org", "--output", str(target)]) == 1
    assert "already exists" in capsys.readouterr().err
    assert target.read_bytes() == original

    # --force replaces a normal file atomically at mode 0600.
    assert cli.main(["init-env", "--admin-email", "second@example.org", "--output", str(target), "--force"]) == 0
    assert target.read_bytes() != original
    assert stat.S_IMODE(target.stat().st_mode) == 0o600

    # Symlinks are ALWAYS refused, even with --force.
    victim = tmp_path / "victim.txt"
    victim.write_text("do-not-touch", encoding="utf-8")
    link = tmp_path / "link.env"
    link.symlink_to(victim)
    capsys.readouterr()
    assert cli.main(["init-env", "--admin-email", "a@example.org", "--output", str(link), "--force"]) == 1
    assert "symlink" in capsys.readouterr().err.lower()
    assert victim.read_text(encoding="utf-8") == "do-not-touch"


def test_cli_init_env_stdout_mode_keeps_secrets_off_stderr(capsys):
    from app import cli

    capsys.readouterr()
    assert cli.main(["init-env", "--admin-email", "pipe@example.org", "--stdout"]) == 0
    captured = capsys.readouterr()
    values = _parse_env_text(captured.out)
    assert values["BOOTSTRAP_ADMIN_EMAIL"] == "pipe@example.org"
    for key in SECRET_KEYS:
        assert values[key] not in captured.err


@pytest.mark.parametrize("bad_args", [
    ["--admin-email", "not-an-email"],
    ["--admin-email", "a$b@example.org"],
    ["--admin-email", "a@example.org\nSECRET_KEY=evil"],
    ["--admin-email", ("a" * 245) + "@example.org"],
    ["--admin-email", "a@example.org", "--port", "0"],
    ["--admin-email", "a@example.org", "--port", "65536"],
    ["--admin-email", "a@example.org", "--bind", "::1%${SECRET_KEY}"],
    ["--admin-email", "a@example.org", "--bind", "fe80::1%eth0"],
    ["--admin-email", "a@example.org", "--bind", "localhost; rm"],
    ["--admin-email", "a@example.org", "--bind", "[127.0.0.1]"],
])
def test_cli_init_env_rejects_malicious_or_invalid_inputs(tmp_path: Path, capsys, bad_args):
    from app import cli

    target = tmp_path / ".env"
    capsys.readouterr()
    rc = cli.main(["init-env", "--output", str(target), *bad_args])
    assert rc == 1
    assert not target.exists()


def test_cli_init_env_hardlink_fallback_writes_mode_600_exclusively(tmp_path: Path, monkeypatch):
    import errno as errno_mod

    from app.platform.services import init_env

    def fail_link(src, dst):
        raise OSError(errno_mod.EOPNOTSUPP, "Operation not supported")

    monkeypatch.setattr(os, "link", fail_link)
    target = tmp_path / ".env"
    content = init_env.render_env(init_env.InitEnvOptions(admin_email="a@example.org"), init_env.generate_secrets())
    init_env.write_env_file(target, content, force=False)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert target.read_text(encoding="utf-8") == content
    with pytest.raises(init_env.InitEnvError, match="already exists"):
        init_env.write_env_file(target, content, force=False)


def test_bootstrap_demo_data_is_refused_in_hosted_mode(monkeypatch):
    from app import hosting
    from app.config import Settings

    monkeypatch.setenv("HOSTED_MODE", "on")
    monkeypatch.setenv("TUNNEL_PEERS", "127.0.0.1")
    settings = Settings(hosted=True, encryption_key="k", session_https_only=True, bootstrap_demo_data=True)
    problems = hosting.startup_problems(settings)
    assert any("BOOTSTRAP_DEMO_DATA" in p for p in problems)


def test_bootstrap_demo_data_startup_hook_calls_blocking_load_and_handles_repeat_starts(settings, monkeypatch):
    from dataclasses import replace

    from app.main import create_app
    from app.platform.services import demo_data

    calls: list[dict] = []

    def fake_load(app, today=None, actor="demo-data", *, wait=False):
        calls.append({"wait": wait, "actor": actor})
        if len(calls) == 1:
            return demo_data.Summary(counts={"assets": 10})
        if len(calls) == 2:
            raise demo_data.AlreadyLoaded("The demo is already loaded.")
        raise demo_data.DemoError("The register is not empty.")

    monkeypatch.setattr(demo_data, "load", fake_load)
    demo_settings = replace(settings, bootstrap_demo_data=True, hosted=False)
    for expected_calls in (1, 2, 3):
        app = create_app(demo_settings)
        app.state.engine.dispose()
        assert len(calls) == expected_calls
    assert all(call["wait"] is True for call in calls)


def test_demo_data_load_wait_flag_uses_blocking_advisory_lock(settings, monkeypatch):
    from dataclasses import replace

    from app.main import create_app
    from app.platform.services import demo_data

    app = create_app(replace(settings, bootstrap_demo_data=False, hosted=False))
    try:
        # Hold the demo advisory lock on a separate connection so wait=False fails immediately,
        # while wait=True selects pg_advisory_xact_lock (verified via SQL interception).
        sql_seen: list[str] = []
        real_connect = app.state.engine.connect

        class _SpyConn:
            def __init__(self, inner):
                self._inner = inner

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, *exc):
                return self._inner.__exit__(*exc)

            def begin(self):
                return self._inner.begin()

            def execute(self, stmt, params=None):
                sql_seen.append(str(stmt))
                return self._inner.execute(stmt, params)

            def scalar(self, stmt, params=None):
                sql_seen.append(str(stmt))
                return self._inner.scalar(stmt, params)

            def __getattr__(self, name):
                return getattr(self._inner, name)

        monkeypatch.setattr(app.state.engine, "connect", lambda: _SpyConn(real_connect()))
        monkeypatch.setattr(demo_data, "_load", lambda *a, **kw: demo_data.Summary(counts={}))
        monkeypatch.setattr(demo_data, "_seal_audit_log", lambda *a, **kw: None)

        demo_data.load(app, wait=True)
        assert any("pg_advisory_xact_lock(" in s for s in sql_seen)
        assert not any("pg_try_advisory_xact_lock(" in s for s in sql_seen)

        sql_seen.clear()
        demo_data.load(app, wait=False)
        assert any("pg_try_advisory_xact_lock(" in s for s in sql_seen)
    finally:
        app.state.engine.dispose()


# ------------------------------------------------------------------------------ set-up SQL
def _admin_env() -> dict[str, str]:
    """libpq variables for the test server's admin login, so no password goes on a command line."""
    url = urlsplit(os.environ["TEST_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://"))
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "PGHOST": url.hostname or "127.0.0.1",
            "PGPORT": str(url.port or 5432), "PGUSER": url.username or "postgres",
            "PGPASSWORD": url.password or "", "PGDATABASE": "postgres"}


def _admin_conn():
    env = _admin_env()
    return psycopg.connect(host=env["PGHOST"], port=env["PGPORT"], user=env["PGUSER"],
                           password=env["PGPASSWORD"], dbname="postgres", autocommit=True)


def _run_sql(user: str | None, db: str | None, password: str | None) -> subprocess.CompletedProcess:
    env = _admin_env()
    for key, value in (("ASSET_REGISTER_DB_USER", user), ("ASSET_REGISTER_DB_NAME", db),
                       ("ASSET_REGISTER_DB_PASSWORD", password)):
        if value is not None:
            env[key] = value
    return subprocess.run(["psql", "-v", "ON_ERROR_STOP=1", "--no-psqlrc", "-f", str(SQL)],
                          env=env, capture_output=True, text=True, timeout=60)


@pytest.fixture
def names():
    """A unique login and database name, dropped afterwards (roles are cluster-wide)."""
    suffix = uuid.uuid4().hex[:10]
    user, db = f"areg_t_{suffix}", f"areg_t_{suffix}_db"
    yield user, db
    with _admin_conn() as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')
        # Only when it exists: DROP ROLE IF EXISTS still needs CREATEROLE, which the CI runner's login lacks (3.7.0).
        if conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (user,)).fetchone():
            conn.execute(f'DROP ROLE "{user}"')


needs_psql = pytest.mark.skipif(shutil.which("psql") is None, reason="psql is not installed")


@pytest.fixture
def superuser_login():
    """Skip unless the test server login is a superuser (3.7.0).

    The test that creates a login through the set-up SQL reads the new login's password hash from pg_authid, which only
    a superuser may read, and it makes a login that owns a database, which needs more than CREATEDB. The CI runner's
    own login has no SUPERUSER; the hosted pull request job's service container does (dev/README.md, "The CI runner").
    """
    with _admin_conn() as conn:
        is_super = conn.execute("SELECT rolsuper FROM pg_roles WHERE rolname = current_user").fetchone()[0]
    if not is_super:
        pytest.skip("the test server login is not a superuser (the set-up SQL test reads pg_authid)")


@needs_psql
def test_sql_creates_a_login_that_owns_its_database_and_is_not_a_superuser(superuser_login, names):
    user, db = names
    password = "A1" * 16
    result = _run_sql(user, db, password)
    assert result.returncode == 0, result.stderr
    assert f"Created login {user} and database {db}" in result.stdout
    assert password not in result.stdout + result.stderr
    with _admin_conn() as conn:
        row = conn.execute("SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls, rolcanlogin, "
                           "rolpassword LIKE 'SCRAM-SHA-256$%%' FROM pg_authid WHERE rolname = %s", (user,)).fetchone()
        assert row == (False, False, False, False, False, True, True)
        owner, acl = conn.execute("SELECT pg_get_userbyid(datdba), datacl::text FROM pg_database WHERE datname = %s",
                                  (db,)).fetchone()
        assert owner == user
        # NULL means the default ACL, under which PUBLIC may connect; "=..." is a PUBLIC entry.
        assert acl is not None and not any(entry.startswith("=") for entry in acl.strip("{}").split(","))
    env = _admin_env()
    with psycopg.connect(host=env["PGHOST"], port=env["PGPORT"], user=user, password=password, dbname=db,
                         autocommit=True) as conn:
        conn.execute("CREATE TABLE probe (id integer)")  # the owner may create the app's tables in public
        assert conn.execute("SELECT current_user").fetchone()[0] == user


@needs_psql
def test_sql_defaults_to_asset_register_names():
    text = SQL.read_text()
    assert "\\set app_user asset_register" in text and "\\set app_db asset_register" in text


@needs_psql
@pytest.mark.parametrize("password, message", [
    (None, "ASSET_REGISTER_DB_PASSWORD is not set"),
    ("Short1", "at least 24 letters and digits"),
    ("x" * 30 + "@:/", "at least 24 letters and digits"),
])
def test_sql_refuses_a_missing_short_or_url_unsafe_password(names, password, message):
    user, db = names
    result = _run_sql(user, db, password)
    assert result.returncode != 0
    assert message in result.stderr
    with _admin_conn() as conn:
        assert conn.execute("SELECT count(*) FROM pg_roles WHERE rolname = %s", (user,)).fetchone()[0] == 0


@needs_psql
@pytest.mark.parametrize("which", ["user", "db"])
def test_sql_refuses_names_that_are_not_plain_identifiers(names, which):
    user, db = names
    bad = 'x"; DROP ROLE postgres; --'
    result = _run_sql(bad if which == "user" else user, bad if which == "db" else db, "A1" * 16)
    assert result.returncode != 0
    assert "must be lower-case letters, digits and underscores" in result.stderr
    with _admin_conn() as conn:
        assert conn.execute("SELECT count(*) FROM pg_roles WHERE rolname = %s", (user,)).fetchone()[0] == 0

"""Wave 35 (DDR-054): Admin-only update notifier, Core zero-outbound default, and host upgrade agent tests."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app import __version__, cli
from app.models import AccessLimit, AppSetting, Company, CustomRole, Tag, User, utcnow
from app.platform.services import update_check
from app.security import hash_password

ROOT = Path(__file__).resolve().parent.parent
UPGRADE_SCRIPT = ROOT / "deploy" / "upgrade-agent" / "assizio-upgrade"


def _login(app, email: str, password: str = "CorrectHorse99!") -> TestClient:
    client = TestClient(app, follow_redirects=False)
    r = client.get("/login")
    csrf = r.text.split('name="csrf_token" value="')[1].split('"')[0]
    resp = client.post("/login", data={"email": email, "password": password, "csrf_token": csrf})
    assert resp.status_code == 303, resp.text
    return client


def _csrf(client: TestClient, path: str = "/account") -> str:
    r = client.get(path)
    assert r.status_code == 200, (path, r.status_code)
    return r.text.split('name="csrf_token" value="')[1].split('"')[0]


def _make_user(db, email: str, role: str, *, custom_role_id: int | None = None, company_id: int | None = None) -> User:
    if company_id is None:
        company = db.query(Company).first()
        assert company is not None
        company_id = company.id
    user = User(
        email=email,
        display_name=email.split("@")[0],
        role=role,
        custom_role_id=custom_role_id,
        password_hash=hash_password("CorrectHorse99!"),
        is_active=True,
        company_id=company_id,
    )
    db.add(user)
    db.flush()
    return user


def _seed_release(db, *, latest: str = "9.9.0", security: bool = False) -> None:
    payload = update_check.validate_release_payload(
        {
            "latest_version": latest,
            "security_advisory": security,
            "released_at": "2027-02-15",
            "image_digest": "sha256:" + ("a" * 64),
            "changelog_entries": [
                {
                    "version": latest,
                    "released_at": "2027-02-15",
                    "security_advisory": security,
                    "highlights": [
                        "Added Generic OIDC SSO for Core.",
                        "Hardened update notifications.",
                    ],
                },
                {
                    "version": "1.0.0",
                    "released_at": "2025-01-01",
                    "highlights": ["Old entry that should be filtered out."],
                },
            ],
        }
    )
    payload["checked_at_utc"] = "2027-01-02T04:17:00Z"
    payload["source"] = "core_feed"
    row = db.get(AppSetting, update_check.KEY_LATEST_CACHE) or AppSetting(key=update_check.KEY_LATEST_CACHE)
    row.value = payload
    row.updated_at = utcnow()
    row.updated_by = "test"
    db.add(row)
    db.commit()


# ---------------------------------------------------------------------------
# 1. Strict semver, schema bounds & Core zero-outbound default
# ---------------------------------------------------------------------------


def test_semver_parsing_and_comparison():
    assert update_check.parse_semver("5.2.0") == (5, 2, 0)
    assert update_check.parse_semver("v5.2.1") == (5, 2, 1)
    assert update_check.parse_semver("05.2.0") is None
    assert update_check.parse_semver("5.2.0-rc1") is None
    assert update_check.parse_semver("5.2") is None
    assert update_check.parse_semver("5.2.0; rm -rf /") is None
    assert update_check.is_newer("5.2.0", "5.1.0") is True
    assert update_check.is_newer("5.1.0", "5.1.0") is False
    assert update_check.is_newer("5.0.9", "5.1.0") is False


def test_core_zero_outbound_default_and_opt_in_fetch(app, db, monkeypatch):
    monkeypatch.delenv("UPDATE_CHECK", raising=False)
    monkeypatch.setenv("ASSIZIO_UPDATE_FEED_URL", "https://releases.assizio.com/core/latest.json")

    calls: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(
            200,
            json={
                "latest_version": "9.8.0",
                "security_advisory": True,
                "released_at": "2027-02-15",
                "changelog_entries": [
                    {
                        "version": "9.8.0",
                        "released_at": "2027-02-15",
                        "security_advisory": True,
                        "highlights": ["Fixed session validation edge case."],
                    }
                ],
            },
        )

    transport = httpx.MockTransport(_handler)

    # Default Core state: disabled -> zero outbound HTTP requests.
    enabled, source = update_check.core_check_enabled(db)
    assert enabled is False
    assert source == "default"
    res = update_check.fetch_core_feed(db, transport=transport)
    assert res.ok is True
    assert res.skipped is True
    assert calls == []

    # Opt-in via DB setting -> single static GET with zero cookies/identifiers/query params.
    update_check.set_core_check_enabled(db, True, "admin@example.test")
    db.commit()
    res2 = update_check.fetch_core_feed(db, transport=transport)
    db.commit()
    assert res2.ok is True
    assert res2.update_available is True
    assert res2.latest_version == "9.8.0"
    assert len(calls) == 1
    req = calls[0]
    assert str(req.url) == "https://releases.assizio.com/core/latest.json"
    assert "cookie" not in {k.lower() for k in req.headers}
    assert "authorization" not in {k.lower() for k in req.headers}
    assert req.url.query == b""

    # Oversized (> 64 KiB) feed payload is rejected cleanly even when Content-Length is omitted (chunked stream).
    class _ChunkedOversize(httpx.SyncByteStream):
        def __iter__(self):
            yield b"{"
            for _ in range(10):
                yield b" " * 8192
            yield b"}"

    oversized = httpx.MockTransport(lambda _r: httpx.Response(200, stream=_ChunkedOversize()))
    bad = update_check.fetch_core_feed(db, force=True, transport=oversized)
    assert bad.ok is False
    assert "64 KiB" in bad.message

    # Redirects are refused (follow_redirects=False).
    redir = httpx.MockTransport(lambda _r: httpx.Response(302, headers={"Location": "https://evil.example/x"}))
    bad_redir = update_check.fetch_core_feed(db, force=True, transport=redir)
    assert bad_redir.ok is False
    assert "HTTP 302" in bad_redir.message


def test_env_update_check_false_locks_opt_in_and_blocks_check_now(app, db, admin_client, monkeypatch):
    monkeypatch.delenv("HOSTED_MODE", raising=False)
    monkeypatch.setenv("UPDATE_CHECK", "false")
    enabled, source = update_check.core_check_enabled(db)
    assert enabled is False
    assert source == "env"
    with pytest.raises(ValueError, match="UPDATE_CHECK"):
        update_check.set_core_check_enabled(db, True, "admin@example.test")

    # Even manual force=True ("Check now") must make ZERO outbound calls when UPDATE_CHECK=false.
    calls: list[httpx.Request] = []
    transport = httpx.MockTransport(lambda req: (calls.append(req), httpx.Response(200, json={}))[1])
    res = update_check.fetch_core_feed(db, force=True, transport=transport)
    assert res.ok is False
    assert res.skipped is True
    assert "UPDATE_CHECK=false" in res.message
    assert calls == []

    page = admin_client.get("/admin/updates")
    assert page.status_code == 200
    assert "Locked off via UPDATE_CHECK=false" in page.text
    assert 'action="/admin/updates/check"' not in page.text


def test_non_https_feed_url_rejected(monkeypatch):
    monkeypatch.setenv("ASSIZIO_UPDATE_FEED_URL", "http://releases.assizio.com/core/latest.json")
    with pytest.raises(ValueError, match="https://"):
        update_check.feed_url()


# ---------------------------------------------------------------------------
# 2. Strict RBAC & Admin-Only Corner Pill
# ---------------------------------------------------------------------------


def test_updates_routes_and_corner_pill_strictly_builtin_admin_only(
    app, db, admin_client, local_mfa_off, monkeypatch
):
    monkeypatch.delenv("HOSTED_MODE", raising=False)
    monkeypatch.delenv("UPDATE_CHECK", raising=False)
    _seed_release(db, latest="9.9.0", security=True)

    # Create Staff, Viewer, Editor, Custom Role (broad grants), and Tag-Limited Admin.
    _make_user(db, "staff@example.test", "staff")
    _make_user(db, "viewer@example.test", "viewer")
    _make_user(db, "editor@example.test", "editor")
    crole = CustomRole(
        name="SuperCustom",
        name_key="supercustom",
        permissions={
            "areas": {"assets": "edit", "contracts": "edit", "people": "edit"},
            "actions": ["run_connectors", "see_reports"],
        },
    )
    db.add(crole)
    db.flush()
    _make_user(db, "custom@example.test", "custom", custom_role_id=crole.id)

    limited_admin = _make_user(db, "limited-admin@example.test", "admin")
    tag = Tag(name="Site-A", name_key="site-a")
    db.add(tag)
    db.flush()
    db.add(AccessLimit(user_id=limited_admin.id, tag_id=tag.id))
    db.commit()

    # Unrestricted built-in Admin sees corner pill and 200 on /admin/updates.
    home_admin = admin_client.get("/")
    assert home_admin.status_code == 200
    assert 'class="update-pill update-pill--security"' in home_admin.text
    assert "Security update 9.9.0" in home_admin.text
    assert 'href="/admin/updates"' in home_admin.text

    upd_page = admin_client.get("/admin/updates")
    assert upd_page.status_code == 200
    assert "Assizio 9.9.0 is available" in upd_page.text
    assert "Added Generic OIDC SSO for Core." in upd_page.text
    assert "Old entry that should be filtered out." not in upd_page.text
    assert "Enable one-click updates" in upd_page.text

    # Missing CSRF on POST returns 403.
    assert admin_client.post("/admin/updates/settings", data={"core_check_enabled": "true"}).status_code == 403

    # Non-Admins, Custom Roles, and Tag-Limited Admins NEVER see pill and get 403 on all /admin/updates endpoints.
    for email, landing in [
        ("staff@example.test", "/my-assets"),
        ("viewer@example.test", "/"),
        ("editor@example.test", "/"),
        ("custom@example.test", "/"),
        ("limited-admin@example.test", "/"),
    ]:
        client = _login(app, email)
        page = client.get(landing)
        assert page.status_code == 200, (email, page.status_code)
        assert "update-pill" not in page.text, f"Corner pill leaked to {email}"
        assert "Security update 9.9.0" not in page.text, f"Update version leaked to {email}"

        assert client.get("/admin/updates").status_code == 403, email
        csrf = _csrf(client, "/account")
        for post_path in (
            "/admin/updates/check",
            "/admin/updates/request",
            "/admin/updates/cancel",
            "/admin/updates/settings",
            "/admin/updates/maintenance",
        ):
            r = client.post(post_path, data={"csrf_token": csrf, "target_version": "9.9.0", "confirm_restart": "yes"})
            assert r.status_code == 403, (email, post_path, r.status_code)


def test_corner_pill_hidden_when_up_to_date(app, db, admin_client):
    _seed_release(db, latest=__version__, security=False)
    home = admin_client.get("/")
    assert home.status_code == 200
    assert "update-pill" not in home.text


def test_service_layer_guards_direct_calls(db, monkeypatch):
    """Test update_check service-layer RBAC, monotonic version, and HOSTED_MODE guards directly."""
    _seed_release(db, latest="9.9.0", security=False)
    viewer = _make_user(db, "direct-viewer@example.test", "viewer")
    admin = _make_user(db, "direct-admin@example.test", "admin")
    db.commit()

    assert update_check.corner_pill(db, viewer, limited=False) is None
    assert update_check.corner_pill(db, admin, limited=True) is None
    assert update_check.corner_pill(db, admin, limited=False) is not None

    # Direct service-level HOSTED_MODE refusal.
    monkeypatch.setenv("HOSTED_MODE", "on")
    with pytest.raises(ValueError, match="managed hosting"):
        update_check.queue_upgrade_request(db, "9.9.0", admin.email)
    monkeypatch.delenv("HOSTED_MODE", raising=False)

    # Direct service-level monotonic version check (even when no cache or stale cache exists).
    row = db.get(AppSetting, update_check.KEY_LATEST_CACHE)
    if row is not None:
        db.delete(row)
        db.commit()
    with pytest.raises(ValueError, match="newer"):
        update_check.queue_upgrade_request(db, "1.0.0", admin.email)
    with pytest.raises(ValueError, match="newer"):
        update_check.queue_upgrade_request(db, __version__, admin.email)


# ---------------------------------------------------------------------------
# 3. One-Click Upgrade Agent State Machine & Setup Mode Opt-In
# ---------------------------------------------------------------------------


def test_one_click_upgrade_request_lifecycle_and_cli(app, db, admin_client, capsys, monkeypatch):
    monkeypatch.delenv("HOSTED_MODE", raising=False)
    _seed_release(db, latest="9.9.0", security=False)

    # Host agent sends heartbeat via CLI.
    rc = cli.main(["update-agent", "heartbeat", "--agent-version", "1", "--image-repo", "ghcr.io/assizio/assizio-core"], app=app)
    assert rc == 0
    capsys.readouterr()

    page = admin_client.get("/admin/updates")
    assert page.status_code == 200
    assert "Host agent connected" in page.text
    assert "Upgrade to 9.9.0" in page.text

    csrf = _csrf(admin_client, "/admin/updates")

    # Missing restart confirmation checkbox refuses to queue.
    r_noconfirm = admin_client.post(
        "/admin/updates/request",
        data={"csrf_token": csrf, "target_version": "9.9.0"},
    )
    assert r_noconfirm.status_code == 303
    assert update_check.poll_upgrade_request(db)["pending_request"] is None

    # Downgrade attempt refused.
    r_down = admin_client.post(
        "/admin/updates/request",
        data={"csrf_token": csrf, "target_version": "1.0.0", "confirm_restart": "yes"},
    )
    assert r_down.status_code == 303
    assert update_check.poll_upgrade_request(db)["pending_request"] is None

    # Valid upgrade request queues cleanly.
    r_ok = admin_client.post(
        "/admin/updates/request",
        data={"csrf_token": csrf, "target_version": "9.9.0", "confirm_restart": "yes"},
    )
    assert r_ok.status_code == 303

    # CLI poll returns compact JSON with pending request.
    assert cli.main(["update-agent", "poll"], app=app) == 0
    polled = json.loads(capsys.readouterr().out)
    assert polled["current_version"] == __version__
    assert polled["pending_request"]["target_version"] == "9.9.0"
    assert polled["pending_request"]["status"] == "queued"
    req_id = polled["pending_request"]["request_id"]

    # Queued page shows Cancel button.
    queued_page = admin_client.get("/admin/updates")
    assert "Upgrade to 9.9.0 is queued." in queued_page.text
    assert "Cancel pending upgrade" in queued_page.text

    # Transition to running -> cancel is refused.
    assert cli.main(
        [
            "update-agent", "report",
            "--request-id", req_id,
            "--status", "running",
            "--target-version", "9.9.0",
            "--message", "Verifying Cosign signature.",
        ],
        app=app,
    ) == 0
    capsys.readouterr()

    with pytest.raises(ValueError, match="already running"):
        update_check.cancel_upgrade_request(db, "admin@example.test")

    # Report succeeded -> clears pending and displays last run + backup path.
    assert cli.main(
        [
            "update-agent", "report",
            "--request-id", req_id,
            "--status", "succeeded",
            "--from-version", __version__,
            "--target-version", "9.9.0",
            "--backup-path", "/var/backups/assizio/assizio-pre-9.9.0.dump",
            "--message", "Upgraded cleanly.",
        ],
        app=app,
    ) == 0
    capsys.readouterr()

    db.expire_all()
    assert update_check.poll_upgrade_request(db)["pending_request"] is None
    done_page = admin_client.get("/admin/updates")
    assert "assizio-pre-9.9.0.dump" in done_page.text


def test_setup_mode_core_opt_in_toggle(app, db, admin_client, monkeypatch):
    monkeypatch.delenv("HOSTED_MODE", raising=False)
    monkeypatch.delenv("UPDATE_CHECK", raising=False)
    setup_page = admin_client.get("/admin/setup?stage=go_live")
    assert setup_page.status_code == 200
    assert "Assizio Core update checks (opt-in)" in setup_page.text

    csrf = _csrf(admin_client, "/admin/setup?stage=go_live")
    r = admin_client.post(
        "/admin/updates/settings",
        data={"csrf_token": csrf, "core_check_enabled": "true", "next": "/admin/setup?stage=go_live"},
    )
    assert r.status_code == 303
    assert r.headers["location"] == "/admin/setup?stage=go_live"
    db.expire_all()
    assert update_check.core_check_enabled(db) == (True, "setting")


def test_hosted_mode_hides_selfhosted_controls_and_saves_maintenance_window(app, db, admin_client, monkeypatch):
    monkeypatch.setenv("HOSTED_MODE", "on")
    _seed_release(db, latest="9.9.0", security=False)

    page = admin_client.get("/admin/updates")
    assert page.status_code == 200
    assert "Preferred maintenance window" in page.text
    assert "Enable one-click updates" not in page.text
    assert "assizio-upgrade" not in page.text
    assert "Update check settings (Assizio Core)" not in page.text
    assert 'action="/admin/updates/check"' not in page.text

    csrf = _csrf(admin_client, "/admin/updates")
    r = admin_client.post(
        "/admin/updates/maintenance",
        data={"csrf_token": csrf, "day": "sunday", "window": "04:00-06:00"},
    )
    assert r.status_code == 303
    db.expire_all()
    assert update_check.get_maintenance_window(db) == {"day": "sunday", "window": "04:00-06:00"}

    # Self-hosted upgrade request, check, and cancel are refused in HOSTED_MODE=on.
    r_req = admin_client.post(
        "/admin/updates/request",
        data={"csrf_token": csrf, "target_version": "9.9.0", "confirm_restart": "yes"},
    )
    assert r_req.status_code == 303
    assert update_check.poll_upgrade_request(db)["pending_request"] is None
    assert update_check.run_check(app, db, force=True).skipped is True
    with pytest.raises(ValueError, match="managed hosting"):
        update_check.cancel_upgrade_request(db, "admin@example.test")


# ---------------------------------------------------------------------------
# 4. Host-Side deploy/upgrade-agent/assizio-upgrade End-to-End Tests
# ---------------------------------------------------------------------------


def _write_fake_bin(bin_dir: Path, name: str, script: str) -> Path:
    path = bin_dir / name
    path.write_text("#!/usr/bin/env bash\nset -euo pipefail\n" + script + "\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _setup_project_dir(tmp_path: Path, *, repo: str = "ghcr.io/assizio/assizio-core", tag: str = "5.1.0") -> Path:
    proj = tmp_path / "assizio"
    proj.mkdir(parents=True, exist_ok=True)
    (proj / "compose.yaml").write_text("services:\n  app:\n    image: test\n", encoding="utf-8")
    env_file = proj / ".env"
    env_file.write_text(
        f"SECRET_KEY=supersecretvalue12345678901234567890\n"
        f"ASSIZIO_IMAGE={repo}\n"
        f"ASSIZIO_TAG={tag}\n"
        f"APP_DB_USER=asset_register\n"
        f"APP_DB_NAME=asset_register\n",
        encoding="utf-8",
    )
    env_file.chmod(0o600)
    return proj


def test_host_agent_refuses_downgrade_and_cosign_failure_and_backup_failure(tmp_path):
    proj = _setup_project_dir(tmp_path, tag="5.1.0")
    backup_dir = tmp_path / "backups"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "calls.log"
    digest = "sha256:" + ("b" * 64)

    _write_fake_bin(
        bin_dir,
        "docker",
        f"""
echo "docker $*" >> "{log_file}"
if [[ "$1" == "pull" ]]; then exit 0; fi
if [[ "$1" == "image" && "$2" == "inspect" ]]; then
  echo "ghcr.io/assizio/assizio-core@{digest}"
  exit 0
fi
if [[ "$1" == "compose" && "$*" == *"app.cli version"* ]]; then
  tag="$(sed -n 's/^ASSIZIO_TAG=//p' "{proj}/.env")"
  echo "app ${{tag:-5.2.0}}; database schema 0015; this build expects 0015"
  exit 0
fi
if [[ "$1" == "compose" && "$*" == *"pg_dump"* ]]; then
  if [[ "${{FAKE_PG_DUMP_FAIL:-0}}" == "1" ]]; then
    echo "pg_dump connection refused" >&2
    exit 1
  fi
  if [[ "${{FAKE_PG_DUMP_BAD_MAGIC:-0}}" == "1" ]]; then
    printf 'NOT-A-VALID-DUMP'
    exit 0
  fi
  printf 'PGDMP-fake-backup-payload'
  exit 0
fi
exit 0
""",
    )
    _write_fake_bin(
        bin_dir,
        "cosign",
        f"""
echo "cosign $*" >> "{log_file}"
if [[ "${{FAKE_COSIGN_FAIL:-0}}" == "1" ]]; then
  echo "no matching signatures" >&2
  exit 1
fi
exit 0
""",
    )

    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}

    # 1. Downgrade refused before any docker/cosign call.
    r_down = subprocess.run(
        [sys.executable, str(UPGRADE_SCRIPT), "--dir", str(proj), "--to", "5.0.0", "--backup-dir", str(backup_dir)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_down.returncode == 1
    assert "non-monotonic" in r_down.stderr
    assert not log_file.exists()

    # 2. Cosign verification failure aborts BEFORE backup or .env modification.
    r_cosign = subprocess.run(
        [sys.executable, str(UPGRADE_SCRIPT), "--dir", str(proj), "--to", "5.2.0", "--backup-dir", str(backup_dir)],
        env={**env, "FAKE_COSIGN_FAIL": "1"},
        capture_output=True,
        text=True,
    )
    assert r_cosign.returncode == 1
    assert "ASSIZIO_TAG=5.1.0" in (proj / ".env").read_text(encoding="utf-8")
    assert not list(backup_dir.glob("*.dump")) if backup_dir.exists() else True

    # 3. Backup failure (or corrupt non-PGDMP output) aborts BEFORE modifying .env or running docker compose up.
    log_file.unlink(missing_ok=True)
    r_bk = subprocess.run(
        [sys.executable, str(UPGRADE_SCRIPT), "--dir", str(proj), "--to", "5.2.0", "--backup-dir", str(backup_dir)],
        env={**env, "FAKE_PG_DUMP_FAIL": "1"},
        capture_output=True,
        text=True,
    )
    assert r_bk.returncode == 1
    assert "backup failed" in r_bk.stderr.lower()
    assert "ASSIZIO_TAG=5.1.0" in (proj / ".env").read_text(encoding="utf-8")
    assert "up -d" not in log_file.read_text(encoding="utf-8")

    r_magic = subprocess.run(
        [sys.executable, str(UPGRADE_SCRIPT), "--dir", str(proj), "--to", "5.2.0", "--backup-dir", str(backup_dir)],
        env={**env, "FAKE_PG_DUMP_BAD_MAGIC": "1"},
        capture_output=True,
        text=True,
    )
    assert r_magic.returncode == 1
    assert "PGDMP" in r_magic.stderr
    assert "ASSIZIO_TAG=5.1.0" in (proj / ".env").read_text(encoding="utf-8")


def test_host_agent_poll_happy_path_core_and_intelligence(tmp_path):
    """Prove host-side poll works for Assizio Intelligence + exchange profile and preserves mode 0600."""
    repo = "assizio.azurecr.io/assizio-intelligence"
    exchange_repo = "assizio.azurecr.io/assizio-exchange-worker"
    proj = _setup_project_dir(tmp_path, repo=repo, tag="5.1.0")
    # Enable exchange profile WITHOUT explicit EXCHANGE_WORKER_IMAGE (P0 #2 regression check).
    with (proj / ".env").open("a", encoding="utf-8") as fh:
        fh.write("COMPOSE_PROFILES=bundled-db,exchange\n")
    backup_dir = tmp_path / "backups"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "calls.log"
    digest = "sha256:" + ("c" * 64)
    ex_digest = "sha256:" + ("d" * 64)

    poll_json = json.dumps(
        {
            "current_version": "5.1.0",
            "pending_request": {
                "request_id": "req-123",
                "from_version": "5.1.0",
                "target_version": "5.2.0",
                "status": "queued",
                # Even if a compromised app tried to inject an evil repo/url, host ignores it completely.
                "image_repo": "evil.example/malicious",
            },
        }
    )

    _write_fake_bin(
        bin_dir,
        "docker",
        f"""
echo "docker $*" >> "{log_file}"
if [[ "$1" == "pull" ]]; then
  echo "PULL:$2" >> "{log_file}"
  exit 0
fi
if [[ "$1" == "image" && "$2" == "inspect" ]]; then
  if [[ "$*" == *"{{{{.Id}}}}"* ]]; then
    echo "sha256:verifiedimageid520"
    exit 0
  fi
  if [[ "$*" == *"{exchange_repo}"* ]]; then
    echo "{exchange_repo}@{ex_digest}"
  else
    echo "{repo}@{digest}"
  fi
  exit 0
fi
if [[ "$1" == "inspect" ]]; then
  echo "sha256:verifiedimageid520"
  exit 0
fi
if [[ "$1" == "compose" && "$*" == *"ps -q app"* ]]; then
  echo "cid-app-520"
  exit 0
fi
if [[ "$1" == "compose" && "$*" == *"app.cli version"* ]]; then
  echo "app 5.2.0; database schema 0015; this build expects 0015"
  exit 0
fi
if [[ "$1" == "compose" && "$*" == *"update-agent poll"* ]]; then
  printf '%s\\n' '{poll_json}'
  exit 0
fi
if [[ "$1" == "compose" && "$*" == *"pg_dump"* ]]; then
  printf 'PGDMP-verified-dump-bytes'
  exit 0
fi
exit 0
""",
    )
    _write_fake_bin(
        bin_dir,
        "cosign",
        f"""
echo "cosign $*" >> "{log_file}"
exit 0
""",
    )

    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}
    r = subprocess.run(
        [
            sys.executable,
            str(UPGRADE_SCRIPT),
            "poll",
            "--dir",
            str(proj),
            "--backup-dir",
            str(backup_dir),
            "--min-free-mb",
            "1",
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr

    calls = log_file.read_text(encoding="utf-8")
    assert f"PULL:{repo}:5.2.0" in calls
    assert f"PULL:{exchange_repo}:5.2.0" in calls
    assert "evil.example" not in calls
    assert f"cosign verify --certificate-identity https://github.com/Assizio/Assizio/.github/workflows/images.yml@refs/tags/v5.2.0 --certificate-oidc-issuer https://token.actions.githubusercontent.com {repo}@{digest}" in calls
    assert f"cosign verify --certificate-identity https://github.com/Assizio/Assizio/.github/workflows/images.yml@refs/tags/v5.2.0 --certificate-oidc-issuer https://token.actions.githubusercontent.com {exchange_repo}@{ex_digest}" in calls
    assert "update-agent heartbeat" in calls
    assert "--status=running" in calls
    assert "--status=succeeded" in calls
    assert "up -d --no-build --pull never" in calls

    # .env updated atomically, mode 0600 preserved, secrets preserved.
    env_path = proj / ".env"
    env_text = env_path.read_text(encoding="utf-8")
    assert "ASSIZIO_TAG=5.2.0" in env_text
    assert "SECRET_KEY=supersecretvalue12345678901234567890" in env_text
    assert stat.S_IMODE(env_path.stat().st_mode) == 0o600

    # Verified backup written at mode 0600.
    dumps = list(backup_dir.glob("assizio-pre-5.2.0-*.dump"))
    assert len(dumps) == 1
    assert dumps[0].read_bytes().startswith(b"PGDMP")
    assert stat.S_IMODE(dumps[0].stat().st_mode) == 0o600


def test_host_agent_blocks_compromised_container_downgrade_and_flag_smuggling(tmp_path):
    """P0 #1 + P1 #5 regression: compromised app cannot forge lower current_version or smuggle --flags."""
    proj = _setup_project_dir(tmp_path, tag="5.2.0")
    backup_dir = tmp_path / "backups"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "calls.log"

    # Compromised container claims current_version=0.0.1 and asks to downgrade to signed 5.1.0,
    # with a flag-smuggling request_id starting with "--".
    poisoned_poll = json.dumps(
        {
            "current_version": "0.0.1",
            "pending_request": {
                "request_id": "--status",
                "target_version": "5.1.0",
                "status": "queued",
            },
        }
    )
    _write_fake_bin(
        bin_dir,
        "docker",
        f"""
echo "docker $*" >> "{log_file}"
if [[ "$1" == "compose" && "$*" == *"update-agent poll"* ]]; then
  printf '%s\\n' '{poisoned_poll}'
  exit 0
fi
exit 0
""",
    )
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}
    r = subprocess.run(
        [sys.executable, str(UPGRADE_SCRIPT), "poll", "--dir", str(proj), "--backup-dir", str(backup_dir)],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 1
    assert "non-monotonic" in r.stderr
    calls = log_file.read_text(encoding="utf-8")
    assert "docker pull" not in calls
    assert "--status=running" not in calls
    assert "--request-id=host-poll" in calls
    assert "--status=failed" in calls
    assert "ASSIZIO_TAG=5.2.0" in (proj / ".env").read_text(encoding="utf-8")


def test_host_agent_refuses_symlink_env_and_installs_systemd_units(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
    target = tmp_path / "real.env"
    target.write_text("ASSIZIO_TAG=5.1.0\n", encoding="utf-8")
    (proj / ".env").symlink_to(target)

    r = subprocess.run(
        [sys.executable, str(UPGRADE_SCRIPT), "--dir", str(proj), "--to", "5.2.0", "--dry-run"],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 1
    assert "symlink" in r.stderr.lower()

    # Now test install-agent --no-systemd with a regular .env.
    proj2 = _setup_project_dir(tmp_path / "clean", tag="5.1.0")
    bin_out = tmp_path / "usr_local_bin" / "assizio-upgrade"
    sysd_out = tmp_path / "systemd"
    r_inst = subprocess.run(
        [
            sys.executable,
            str(UPGRADE_SCRIPT),
            "install-agent",
            "--dir",
            str(proj2),
            "--backup-dir",
            str(tmp_path / "bk"),
            "--bin-path",
            str(bin_out),
            "--systemd-dir",
            str(sysd_out),
            "--no-systemd",
        ],
        capture_output=True,
        text=True,
    )
    assert r_inst.returncode == 0, r_inst.stderr
    assert bin_out.is_file()
    assert stat.S_IMODE(bin_out.stat().st_mode) == 0o755
    svc = (sysd_out / "assizio-upgrade-agent.service").read_text(encoding="utf-8")
    tmr = (sysd_out / "assizio-upgrade-agent.timer").read_text(encoding="utf-8")
    assert "poll --dir" in svc
    assert "NoNewPrivileges=true" in svc
    assert "OnUnitActiveSec=60s" in tmr


def test_host_agent_anchors_version_when_init_env_omits_assizio_tag(tmp_path):
    """P1-1 regression: fresh init-env .env omits ASSIZIO_TAG; host agent resolves via Compose JSON or compose.yaml."""
    proj = tmp_path / "fresh"
    proj.mkdir()
    (proj / "compose.yaml").write_text(
        "services:\n  app:\n    image: ${ASSIZIO_IMAGE:-ghcr.io/assizio/assizio-core}:${ASSIZIO_TAG:-5.1.0}\n",
        encoding="utf-8",
    )
    (proj / ".env").write_text("SECRET_KEY=abc123456789012345678901234567890123\n", encoding="utf-8")
    (proj / ".env").chmod(0o600)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # Fake docker rejects Go templates on `compose images` (matching real Docker Compose v2) and outputs JSON on `--format json`.
    _write_fake_bin(
        bin_dir,
        "docker",
        """
if [[ "$1" == "compose" && "$2" == "images" ]]; then
  if [[ "$*" == *"--format json"* ]]; then
    printf '[{"Repository":"ghcr.io/assizio/assizio-core","Tag":"5.1.0"}]\\n'
    exit 0
  fi
  echo "invalid format" >&2
  exit 1
fi
exit 0
""",
    )
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}
    r = subprocess.run(
        [sys.executable, str(UPGRADE_SCRIPT), "--dir", str(proj), "--to", "5.2.0", "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    out = json.loads(r.stdout)
    assert out["from_version"] == "5.1.0"
    assert out["target_version"] == "5.2.0"

    # Also refuses downgrade against the anchored 5.1.0 version.
    r_down = subprocess.run(
        [sys.executable, str(UPGRADE_SCRIPT), "--dir", str(proj), "--to", "5.0.0", "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_down.returncode == 1
    assert "non-monotonic" in r_down.stderr

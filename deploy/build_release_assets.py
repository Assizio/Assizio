"""Generate standalone Assizio Core GitHub Release assets for zero-git-clone installs.

Produces self-contained deployment files directly from a clean Core repository checkout:
- ``compose.yaml``: standalone Compose file without ``build:`` directives and with PostgreSQL
  first-start scripts embedded as inline Compose ``configs:`` so ``docker compose up -d`` works
  in an empty folder without cloning the repository.
- ``env.example``: clean example environment file (without a leading dot so GitHub Releases
  preserves the exact filename).
- ``assizio-upgrade``: host-side verified upgrade CLI and opt-in systemd agent.
- ``CHECKSUMS.txt``: SHA-256 manifest of the generated release assets.

Usage:
    python3 deploy/build_release_assets.py --out /tmp/release-assets
"""
from __future__ import annotations

import argparse
import hashlib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


def _escape_compose_dollars(text: str) -> str:
    """Double every ``$`` so Docker Compose interpolation preserves literal ``$`` / ``$$``."""
    return text.replace("$", "$$")


def render_standalone_compose(source_root: Path) -> str:
    """Convert a clean Assizio Core ``compose.yaml`` into a self-contained single-file Compose spec."""
    compose_path = source_root / "compose.yaml"
    init_sh_path = source_root / "deploy" / "postgres" / "initdb" / "10-create-app-database.sh"
    init_sql_path = source_root / "deploy" / "postgres" / "create-app-database.sql"

    raw = compose_path.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)
    if not isinstance(doc, dict) or "services" not in doc:
        raise ValueError("compose.yaml is invalid.")

    # Remove local build directives so standalone users always pull signed pre-built images.
    for service in doc["services"].values():
        if isinstance(service, dict):
            service.pop("build", None)

    # Replace relative ./deploy/postgres bind mounts on db with inline Compose configs.
    db = doc["services"]["db"]
    db_volumes = [
        vol for vol in db.get("volumes", [])
        if not (isinstance(vol, str) and vol.startswith("./deploy/postgres/"))
    ]
    db["volumes"] = db_volumes
    db["configs"] = [
        {
            "source": "db_init_sh",
            "target": "/docker-entrypoint-initdb.d/10-create-app-database.sh",
            "mode": 0o555,
        },
        {
            "source": "db_init_sql",
            "target": "/opt/asset-register/create-app-database.sql",
            "mode": 0o444,
        },
    ]

    init_sh = _escape_compose_dollars(init_sh_path.read_text(encoding="utf-8"))
    init_sql = _escape_compose_dollars(init_sql_path.read_text(encoding="utf-8"))
    doc["configs"] = {
        "db_init_sh": {"content": init_sh},
        "db_init_sql": {"content": init_sql},
    }

    # Drop the YAML anchor helper key once resolved into app and worker services.
    doc.pop("x-app-environment", None)

    header = (
        "# Assizio standalone Docker Compose file (generated from verified Core export).\n"
        "# Quick start (no git clone required):\n"
        "#   docker run --rm --user \"$(id -u):$(id -g)\" -v \"$PWD:/work\" ghcr.io/assizio/assizio-core:<version> \\\n"
        "#     python -m app.cli init-env --output /work/.env --admin-email you@example.org\n"
        "#   docker compose up -d\n"
        "#\n"
        "# To upgrade to Assizio Intelligence, set ASSIZIO_IMAGE=assizio.azurecr.io/assizio-intelligence\n"
        "# in .env, sign in with docker login assizio.azurecr.io, and run: docker compose up -d\n\n"
    )
    return header + yaml.safe_dump(doc, sort_keys=False, width=120)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def build_standalone_assets(
    out_dir: Path,
    *,
    source_root: Path = ROOT,
    extra_checksum_files: list[Path] | None = None,
) -> dict[str, Path]:
    """Write ``compose.yaml``, ``env.example``, ``assizio-upgrade``, and ``CHECKSUMS.txt`` into ``out_dir``."""
    out_dir.mkdir(parents=True, exist_ok=True)

    compose_text = render_standalone_compose(source_root)
    env_text = (source_root / "env.example").read_text(encoding="utf-8")
    upgrade_src = source_root / "deploy" / "upgrade-agent" / "assizio-upgrade"
    upgrade_text = upgrade_src.read_text(encoding="utf-8")

    compose_out = out_dir / "compose.yaml"
    env_out = out_dir / "env.example"
    upgrade_out = out_dir / "assizio-upgrade"
    compose_out.write_text(compose_text, encoding="utf-8")
    env_out.write_text(env_text, encoding="utf-8")
    upgrade_out.write_text(upgrade_text, encoding="utf-8")
    upgrade_out.chmod(0o755)

    hashed_files: list[Path] = [compose_out, env_out, upgrade_out]
    for extra in extra_checksum_files or []:
        extra_path = Path(extra)
        if not extra_path.is_file():
            raise FileNotFoundError(f"Extra release file not found: {extra_path}")
        hashed_files.append(extra_path)

    checksum_lines = [
        f"{sha256_file(path)}  {path.name}"
        for path in sorted(hashed_files, key=lambda p: p.name)
    ]
    checksums_out = out_dir / "CHECKSUMS.txt"
    checksums_out.write_text("\n".join(checksum_lines) + "\n", encoding="utf-8")
    return {
        "compose.yaml": compose_out,
        "env.example": env_out,
        "assizio-upgrade": upgrade_out,
        "CHECKSUMS.txt": checksums_out,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build standalone Assizio Core GitHub Release assets.")
    parser.add_argument("--out", required=True, help="Output directory for release assets.")
    parser.add_argument(
        "--source-root",
        default=str(ROOT),
        help="Core repository checkout root (defaults to this script's repository root).",
    )
    parser.add_argument(
        "--tarball",
        action="append",
        default=[],
        help="Additional release file(s) to include in CHECKSUMS.txt.",
    )
    args = parser.parse_args(argv)
    build_standalone_assets(
        Path(args.out),
        source_root=Path(args.source_root),
        extra_checksum_files=[Path(p) for p in args.tarball],
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

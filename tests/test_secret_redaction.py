"""Secret-leak guardrails preserved after retiring the in-app support intake."""
from __future__ import annotations

import re
from pathlib import Path

from app.config import Settings

ROOT = Path(__file__).resolve().parents[1]


def _product_code(*suffixes: str):
    for root_name in ("app", "ee"):
        base = ROOT / root_name
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*")):
            if not path.is_file() or path.suffix not in suffixes:
                continue
            parts = path.relative_to(ROOT).parts
            if any(p in ("__pycache__", "tests", "vendor") for p in parts):
                continue
            yield path


def test_no_register_code_holds_or_sends_a_github_token():
    """The register's code never names GitHub's API, a GitHub token, or a GitHub credential setting."""
    patterns = re.compile(r"api\.github\.com|ghp_|github_pat_|gho_|ghs_|GITHUB_|github_token|INTAKE_GITHUB", re.I)
    offenders = []
    for path in _product_code(".py", ".html", ".js", ".json", ".css"):
        for n, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            if patterns.search(line):
                offenders.append(f"{path.relative_to(ROOT)}:{n}")
    assert offenders == []
    fields = set(Settings.__dataclass_fields__)
    assert not [f for f in fields if "github" in f.lower()]

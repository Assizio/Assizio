"""Template files for tests that read the source of the templates (they live in domain packages, issue #415).

``TemplateTree()`` stands in for the old ``app/templates`` directory: ``tree / "name.html"`` is that template's
file wherever it is, and ``glob`` and ``rglob`` cover every template directory.
"""
from __future__ import annotations

from pathlib import Path

from app.templating import template_dirs, template_names


def template_path(name: str) -> Path:
    found = template_names().get(name)
    if found is None:
        raise FileNotFoundError(f"no template named {name}")
    return found


def template_name(path: Path) -> str:
    """The name of a template file: its path below the template directory it is in."""
    for directory in template_dirs():
        if directory in path.parents:
            return path.relative_to(directory).as_posix()
    raise ValueError(f"{path} is not in a template directory")


class TemplateTree:
    def __truediv__(self, name: str) -> Path:
        return template_path(name)

    def glob(self, pattern: str) -> list[Path]:
        return [p for d in template_dirs() for p in d.glob(pattern)]

    def rglob(self, pattern: str) -> list[Path]:
        return [p for d in template_dirs() for p in d.rglob(pattern)]


def product_code(*suffixes: str) -> list[Path]:
    """Every shipped file with one of these suffixes: Core's in app/ and, where they are present, the packages in ee/.

    A scan that must hold for the whole product uses this, so that code moving between the two stays covered.
    """
    root = Path(__file__).resolve().parents[1]
    files = [*(root / "app").rglob("*"), *(p for p in (root / "ee").rglob("*") if "tests" not in p.relative_to(root).parts)]
    return sorted(p for p in files if p.suffix in suffixes and p.is_file())

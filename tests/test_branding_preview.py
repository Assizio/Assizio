"""The branding page's live accent preview (2.28.0): app/static/js/branding-form.js works the accent shades out the
way services/branding.accent_tokens() does, so the preview shows what saving would give. Runs the script under Node
over random colours and expects the server's values exactly; skipped where Node is not installed."""
from __future__ import annotations

import json
import random
import shutil
import subprocess
from pathlib import Path

import pytest
from lxml.html import document_fromstring

from app.platform.services import branding as brand
from tests.html_query import one

SCRIPT = Path(__file__).resolve().parent.parent / "app" / "static" / "js" / "branding-form.js"
RUNNER = """
const lib = require(process.argv[1]);
let input = "";
process.stdin.on("data", (chunk) => { input += chunk; });
process.stdin.on("end", () => {
  const out = {};
  for (const colour of JSON.parse(input)) { out[colour] = lib.accentTokens(colour); }
  process.stdout.write(JSON.stringify(out));
});
"""


def _colours() -> list[str]:
    rng = random.Random(2028)
    fixed = ["#000000", "#ffffff", brand.NEUTRAL_PRIMARY, "#ff0000", "#00ff00", "#0000ff", "#1e293b", "#0b7285",
             "#808080", "#ffff00", "#7f7f7f", "#123456", "#FEDCBA"]
    return fixed + ["#%06x" % rng.randrange(0x1000000) for _ in range(1500)]


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is not installed")
def test_the_preview_script_works_out_the_same_accent_shades_as_the_server():
    colours = _colours()
    done = subprocess.run(["node", "-e", RUNNER, str(SCRIPT)], input=json.dumps(colours), capture_output=True,
                          text=True, timeout=120, check=True)
    from_script = json.loads(done.stdout)
    differences = []
    for colour in colours:
        expected = {token: list(pair) for token, pair in brand.accent_tokens(colour.lower()).items()}
        if from_script[colour] != expected:
            differences.append((colour, from_script[colour], expected))
    assert not differences, differences[:3]


def test_the_branding_page_has_the_live_preview_hidden_until_the_script_shows_it(admin_client):
    page = admin_client.get("/admin/branding/edit").text
    preview = one(document_fromstring(page).xpath("//*[@data-brand-live]"), "live preview")
    assert "brand-live-wrap" in preview.classes and "hidden" in preview.attrib
    for theme in ("light", "dark"):
        assert preview.xpath(".//*[@data-brand-theme=$theme]", theme=theme)
    assert 'data-brand-theme="light"' in page and 'data-brand-theme="dark"' in page
    assert "Preview (saved branding)" in admin_client.get("/admin/branding").text  # the server-drawn preview stays for pages without script
    source = SCRIPT.read_text()
    assert "style.setProperty" in source and "innerHTML" not in source and ".setAttribute(\"style\"" not in source

"""Boot a fresh Core database and follow one asset through the browser."""
import csv
import os
import re
import socket
import threading
import time
from dataclasses import replace

import pytest
import uvicorn

from app.main import create_app
from app.platform import extensions
from app.platform.services import entitlements


@pytest.fixture
def app(settings):
    extensions.reset_for_tests(allow_ee=False)
    try:
        application = create_app(replace(settings, licence_key=""))
        try:
            assert not entitlements.current(application).visible_modules()
            yield application
        finally:
            application.state.engine.dispose()
    finally:
        extensions.reset_for_tests(allow_ee=True)


@pytest.fixture
def register(local_mfa_off):
    # Bind before starting the thread so parallel workers cannot claim the same port.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(local_mfa_off, log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 15
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline, "Core did not start"
                time.sleep(0.02)
            yield f"http://127.0.0.1:{sock.getsockname()[1]}"
        finally:
            server.should_exit = True
            thread.join(timeout=15)
            assert not thread.is_alive()


def test_import_edit_export_and_audit(register, settings):
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=os.getenv("ASSIZIO_PLAYWRIGHT_CHROME") or pw.chromium.executable_path)
        page = browser.new_page(base_url=register)
        page.set_default_timeout(8000)
        page.goto("/login")
        page.fill("#email", settings.bootstrap_admin_email)
        page.fill("#password", settings.bootstrap_admin_password)
        page.click('form[action="/login"] button[type=submit]')
        page.wait_for_url(re.compile(r"/$"))

        page.goto("/import/assets")
        page.set_input_files('input[name=file]', {
            "name": "delivery.csv", "mimeType": "text/csv",
            "buffer": b"asset_tag,name,category\n,Loan laptop,hardware\n",
        })
        page.get_by_role("button", name="Check file").click()
        page.check("#confirm")
        page.get_by_role("button", name="Apply import").click()
        page.get_by_role("link", name="Loan laptop").first.click()
        assert re.search(r"/assets/\d+", page.url)
        page.get_by_role("link", name="Edit", exact=True).click()
        page.fill("#name", "Reception laptop")
        page.click('form[action$="/edit"] button[type=submit]')
        page.get_by_text("Reception laptop", exact=True).first.wait_for()

        page.goto("/assets")
        page.click('button[popovertarget="assets-more"]')
        with page.expect_download() as download:
            page.locator('a[href^="/export/assets.csv"]').first.click()
        with download.value.path().open(encoding="utf-8-sig", newline="") as stream:
            row, = csv.DictReader(stream)
        assert row["name"] == "Reception laptop" and row["asset_tag"]

        page.goto("/audit")
        audit = page.locator("table.audit").inner_text()
        assert "Imported 1 new and 0 updated assets" in audit
        assert f"Updated {row['asset_tag']}" in audit
        browser.close()

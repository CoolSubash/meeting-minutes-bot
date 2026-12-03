"""Browser tests: the real app on a local port, fake Azure services, headless Chromium.

Run with:  pip install playwright && python -m playwright install chromium && pytest tests/e2e
They are skipped when Playwright is not installed, so `pytest -q` stays fast.
"""
import threading

import pytest

playwright_api = pytest.importorskip("playwright.sync_api")

from werkzeug.serving import make_server  # noqa: E402

from minutes_bot import app as app_module  # noqa: E402
from minutes_bot import mailer, storage  # noqa: E402

TRANSCRIPT = ("Okay team, we decided to launch the new website on Friday. Maya will finish the login page "
              "by Thursday. Jordan will write the API tests by next Monday. We also agreed to hold the demo "
              "on Wednesday.")


@pytest.fixture(autouse=True)
def _fixed_today():
    """Override the unit-test fixture: the browser uses the real date, so the server must too."""


@pytest.fixture
def outbox():
    return []


@pytest.fixture
def server(monkeypatch, outbox):
    storage.reset_store()
    monkeypatch.setattr(app_module, "prepare_audio", lambda source, output: output)
    monkeypatch.setattr(app_module, "transcribe", lambda path, language="en-US": {
        "transcript": TRANSCRIPT, "language": language, "duration_seconds": 12,
        "confidence": 0.62 if language == "en-US" else 0.71,
        "words": [{"word": "maya", "confidence": 0.41, "offset": 3.0}]})
    monkeypatch.setattr(app_module, "analyze_text", lambda text: {
        "key_phrases": ["login page"], "entities": [], "sentiment": {"label": "positive", "score": 0.9}})
    monkeypatch.setattr(app_module, "synthesize", lambda text, voice: {
        "summary_audio": "", "char_count": len(text), "voice": voice})
    monkeypatch.setattr(mailer, "send_password_reset",
                        lambda to, name, link, minutes: outbox.append(link) or True)
    http = make_server("127.0.0.1", 0, app_module.app, threaded=True)
    monkeypatch.setenv("PUBLIC_BASE_URL", f"http://127.0.0.1:{http.server_port}")
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{http.server_port}"
    http.shutdown()


@pytest.fixture(scope="session")
def browser():
    with playwright_api.sync_playwright() as p:
        chromium = p.chromium.launch()
        yield chromium
        chromium.close()


def _tab(browser, bypass_csp):
    context = browser.new_context(viewport={"width": 1360, "height": 900}, accept_downloads=True,
                                  bypass_csp=bypass_csp)
    tab = context.new_page()
    tab.errors = []
    tab.on("pageerror", lambda error: tab.errors.append(str(error)))
    # A 401 is expected when a test signs in with a wrong or deleted account; anything else is a bug.
    tab.on("console", lambda message: message.type == "error" and "status of 401" not in message.text
           and tab.errors.append(message.text))
    tab.on("dialog", lambda dialog: (tab.errors.append(f"native dialog: {dialog.message}"), dialog.dismiss()))
    return context, tab


@pytest.fixture
def page(browser):
    """A browser tab that fails the test on any JavaScript error.

    Playwright's wait_for_function evaluates strings, which the app's strict CSP forbids,
    so these journey tests bypass CSP. test_strict_csp_* uses `strict_page` instead.
    """
    context, tab = _tab(browser, bypass_csp=True)
    yield tab
    errors = tab.errors
    context.close()
    assert errors == [], errors


@pytest.fixture
def strict_page(browser):
    """A tab with the real CSP enforced: any violation is logged as a console error."""
    context, tab = _tab(browser, bypass_csp=False)
    yield tab
    errors = tab.errors
    context.close()
    assert errors == [], errors


def sign_up(page, server, email="e2e@example.com"):
    page.goto(server)
    page.click("#tab-signup")
    page.fill("#auth-name", "Test User")
    page.fill("#auth-email", email)
    page.fill("#auth-password", "a-long-password")
    page.click("#auth-submit")
    page.wait_for_selector("#view-new:not([hidden])")


def create_meeting(page, title, meeting_date=None):
    page.click("[data-nav=new]")
    page.set_input_files("#file", files=[{"name": "m.wav", "mimeType": "audio/wav", "buffer": b"RIFF"}])
    page.fill("#title", title)
    if meeting_date:
        page.fill("#date", meeting_date)
    page.click("#submit")
    page.wait_for_function(f"document.getElementById('results-title').textContent === {title!r}")

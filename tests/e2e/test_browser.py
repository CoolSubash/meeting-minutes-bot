"""End-to-end checks of the main user journeys in a real browser."""
from datetime import date, timedelta

from .conftest import create_meeting, sign_up


def iso(days_ago=0):
    return (date.today() - timedelta(days=days_ago)).isoformat()


def test_meeting_flow_edit_notes_and_calendar(page, server):
    sign_up(page, server)
    create_meeting(page, "Sprint planning")
    assert page.locator("mark.low-word").count() == 1          # Part H: low-confidence word highlighted
    assert page.is_visible("#quality-note")                     # Part H: retry explained

    page.click("#items-edit")
    page.click("#items-add")
    row = page.locator("#items tr").last
    row.locator("input[type=text]").nth(0).fill("Book the demo room")
    row.locator("input[type=date]").fill(iso(-3))
    page.click("#items-save")
    page.wait_for_selector("#items-edit:not([hidden])")
    assert page.locator("#items tr").count() == 4

    page.locator("#items tr").first.locator("input.done-box").check()
    page.wait_for_function("document.getElementById('items-progress').textContent.startsWith('1 of 4')")

    page.fill("#notes", "Ask IT about staging")
    page.wait_for_function("document.getElementById('notes-state').textContent === 'Saved'")

    page.click("#calendar-open")
    page.wait_for_selector("#calendar-dialog[open]")
    assert "calendar.google.com" in page.locator(".cal-links a").first.get_attribute("href")
    with page.expect_download() as download:
        page.click("#calendar-ics")
    assert "BEGIN:VEVENT" in open(download.value.path()).read()


def test_meeting_dates_pages_filters_and_delete(page, server):
    sign_up(page, server)
    assert page.get_attribute("#date", "max") == iso(0)
    assert page.get_attribute("#date", "min") == iso(30)
    for title, days_ago in (("Kickoff", 20), ("Design review", 3), ("Standup", 0)):
        create_meeting(page, title, iso(days_ago))

    page.click("[data-nav=meetings]")
    page.wait_for_selector(".meeting-row")
    rows = page.locator(".meeting-row")
    assert rows.count() == 3
    page.click("[data-range='7']")
    page.wait_for_function("document.querySelectorAll('.meeting-row').length === 2")
    page.fill("#list-search", "design")
    page.wait_for_function("document.querySelectorAll('.meeting-row').length === 1")

    page.click(".meeting-open")
    page.wait_for_selector("#view-meeting:not([hidden])")
    page.click("#meeting-delete")
    page.wait_for_selector("#confirm-dialog[open]")
    assert page.evaluate("document.activeElement.id") == "confirm-cancel"   # safe default
    page.click("#confirm-ok")
    page.wait_for_selector("#view-list:not([hidden])")
    page.click("#list-clear")
    page.wait_for_function("document.querySelectorAll('.meeting-row').length === 2")


def test_forgot_and_reset_password(page, server, outbox):
    sign_up(page, server, "reset@example.com")
    page.click("#signout")
    page.click("#forgot-link")
    page.fill("#forgot-email", "reset@example.com")
    page.click("#forgot-submit")
    page.wait_for_selector("#panel-sent:not([hidden])")

    page.goto(outbox[-1] + "x")                       # tampered link
    page.wait_for_selector("#panel-expired:not([hidden])")
    page.goto(outbox[-1])
    page.wait_for_selector("#panel-reset:not([hidden])")
    page.fill("#reset-password", "brand-new-password")
    page.fill("#reset-confirm", "brand-new-password")
    page.click("#reset-submit")
    page.wait_for_selector("#app-view:not([hidden])")


def test_strict_csp_and_dark_mode(strict_page, server):
    """With the real CSP on, a full sign-up -> meeting -> pages run logs no violations."""
    page = strict_page
    response = page.goto(server)
    csp = response.headers["content-security-policy"]
    assert "'unsafe-inline'" not in csp and "'unsafe-eval'" not in csp
    page.wait_for_selector("#auth-view:not([hidden])")
    toggle = page.locator(".auth-theme [data-theme-toggle]")
    toggle.click()                                     # auto -> light
    toggle.click()                                     # light -> dark
    assert page.evaluate("() => document.documentElement.dataset.theme") == "dark"
    page.reload()
    page.wait_for_selector("#auth-view:not([hidden])")
    assert page.evaluate("() => document.documentElement.dataset.theme") == "dark"
    assert page.evaluate("() => getComputedStyle(document.body).backgroundColor") == "rgb(17, 23, 21)"

    page.click("#tab-signup")
    page.fill("#auth-name", "Strict")
    page.fill("#auth-email", "strict@example.com")
    page.fill("#auth-password", "a-long-password")
    page.click("#auth-submit")
    page.wait_for_selector("#view-new:not([hidden])")
    page.set_input_files("#file", files=[{"name": "m.wav", "mimeType": "audio/wav", "buffer": b"RIFF"}])
    page.click("#submit")
    page.wait_for_selector("#view-meeting:not([hidden])")
    page.wait_for_selector("#results:not([hidden])")
    page.click("[data-nav=meetings]")
    page.wait_for_selector(".meeting-row")
    page.click("#account-open")
    page.wait_for_selector("#account-dialog[open]")
    # strict_page fails the test if the browser reported any CSP violation along the way


def test_phone_layout(page, server):
    page.set_viewport_size({"width": 390, "height": 844})
    sign_up(page, server, "phone@example.com")
    create_meeting(page, "Phone meeting")
    width = page.evaluate("document.documentElement.scrollWidth")
    assert width <= 390, f"page scrolls sideways on a phone ({width}px)"


def test_progress_checklist_follows_the_server(page, server, monkeypatch):
    import time as clock
    from minutes_bot import app as app_module
    real = app_module.transcribe

    def slow(path, language="en-US"):
        clock.sleep(1.5)                     # long enough for the page to poll "transcribing"
        return real(path, language)

    monkeypatch.setattr(app_module, "transcribe", slow)
    sign_up(page, server, "progress@example.com")
    page.set_input_files("#file", files=[{"name": "m.wav", "mimeType": "audio/wav", "buffer": b"RIFF"}])
    page.click("#submit")
    page.wait_for_selector("#steps li[data-step=transcribing].active")
    assert "done" in page.get_attribute("#steps li[data-step=upload]", "class")
    page.wait_for_selector("#view-meeting:not([hidden])")
    assert page.is_hidden("#steps")


def test_my_tasks_page(page, server):
    sign_up(page, server, "tasks@example.com")
    create_meeting(page, "Sprint planning")
    page.click("[data-nav=tasks]")
    page.wait_for_selector(".task-row")
    assert page.locator(".task-row").count() == 3
    assert page.inner_text("#nav-tasks") == "3"
    page.locator(".task-row").first.locator("input.done-box").check()
    page.wait_for_function("document.querySelectorAll('.task-row').length === 2")
    assert page.inner_text("#nav-tasks") == "2"
    page.click("[data-show=done]")
    page.wait_for_function("document.querySelectorAll('.task-row.is-done').length === 1")
    page.click(".task-meta a")
    page.wait_for_selector("#view-meeting:not([hidden])")
    page.wait_for_function("document.getElementById('items-progress').textContent.startsWith('1 of 3')")


def test_share_minutes(page, server, monkeypatch):
    from minutes_bot import mailer
    sent = []
    monkeypatch.setattr(mailer, "email_configured", lambda: True)
    monkeypatch.setattr(mailer, "send_minutes", lambda to, *rest: sent.append(to) or True)
    sign_up(page, server, "share@example.com")
    create_meeting(page, "Sprint planning")
    page.click("#share-open")
    page.wait_for_selector("#share-dialog[open]")
    page.fill("#share-emails", "maya@example.com, not-an-email")
    assert page.is_disabled("#share-send")
    page.fill("#share-emails", "maya@example.com, jordan@example.com")
    assert page.inner_text("#share-send") == "Send to 2 people"
    page.click("#share-send")
    page.wait_for_selector("#share-dialog:not([open])", state="attached")
    assert sent == [["jordan@example.com", "maya@example.com"]]


def test_delete_account(page, server):
    sign_up(page, server, "leaving@example.com")
    create_meeting(page, "Last meeting")
    page.click("#account-open")
    page.click("#delete-open")
    page.wait_for_selector("#delete-dialog[open]")
    page.wait_for_function("document.getElementById('delete-count').textContent.includes('1 meeting')")
    page.fill("#delete-confirm", "leaving@example.com")
    assert page.is_disabled("#delete-submit")             # password still missing
    page.fill("#delete-password", "a-long-password")
    page.click("#delete-submit")
    page.wait_for_selector("#auth-view:not([hidden])", timeout=10000)
    page.fill("#auth-email", "leaving@example.com")
    page.fill("#auth-password", "a-long-password")
    page.click("#auth-submit")
    page.wait_for_selector("#auth-error:not([hidden])")


def test_speaker_labels_and_naming(page, server, monkeypatch):
    from minutes_bot import app as app_module
    from tests.test_speakers import SEGMENTS, TRANSCRIPT, speaker_turns
    monkeypatch.setattr(app_module, "transcribe", lambda path, language="en-US": {
        "transcript": TRANSCRIPT, "language": language, "duration_seconds": 16.0, "confidence": 0.95,
        "words": [], "turns": speaker_turns(SEGMENTS), "speakers": 2})
    sign_up(page, server, "speakers@example.com")
    create_meeting(page, "Launch")
    assert page.is_visible("#speakers-block")
    page.click("#transcript-summary")
    assert page.locator("#transcript .turn").count() == 3
    assert page.locator("#transcript .turn-who").all_text_contents() == ["Speaker 1", "Speaker 2", "Speaker 1"]
    assert page.is_visible("#transcript .turn-who")
    assert page.locator("#items tr:has-text('Speaker 2')").count() == 1
    page.fill("#speaker-fields input[data-speaker='Speaker 2']", "Jordan")
    page.click("#speakers-save")
    page.wait_for_function("document.getElementById('speakers-state').textContent === 'Saved'")
    assert page.locator("#transcript .turn-who").all_text_contents() == ["Speaker 1", "Jordan", "Speaker 1"]
    assert page.locator("#items tr:has-text('Jordan')").count() == 1
    assert page.locator("#items tr:has-text('Speaker 2')").count() == 0

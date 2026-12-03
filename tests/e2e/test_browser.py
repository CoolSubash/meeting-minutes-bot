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

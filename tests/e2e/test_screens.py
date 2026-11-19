"""End-to-end tests of every screen, driven in a real browser as an advisor would use them."""

from __future__ import annotations

import re
import time

import pytest
from playwright.sync_api import Browser, Page, expect

from tests.e2e.conftest import PASSWORD, USER, create_testset_case, shot

pytestmark = pytest.mark.e2e


def no_horizontal_scroll(page: Page) -> None:
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth + 1")


def test_sign_in_rejects_wrong_password(browser: Browser, server: str) -> None:
    ctx = browser.new_context()
    pg = ctx.new_page()
    pg.goto(f"{server}/")
    expect(pg.locator("#login-form")).to_be_visible()  # unauthenticated users land on sign-in
    pg.fill("#u", USER)
    pg.fill("#p", "wrong")
    pg.click("button[type=submit]")
    expect(pg.locator("#login-err")).to_have_text("Wrong username or password")
    shot(pg, "01_sign_in")
    pg.fill("#p", PASSWORD)
    pg.click("button[type=submit]")
    expect(pg.locator("h1")).to_have_text("Queue")
    expect(pg.locator(".mode")).to_have_text("Synthetic data only")
    ctx.close()


def test_queue_and_secondary_review(page: Page) -> None:
    expect(page.locator(".empty")).to_contain_text("No cases yet")
    create_testset_case(page, "c01")

    expect(page.locator("[data-testid=nurse-message]")).to_contain_text("Denial received from Harvard Pilgrim")
    expect(page.locator("[data-testid=hospital-day]")).to_have_text("5")
    day3 = page.locator("[data-testid=day-grid] tr[data-day='3']")
    expect(day3.locator(".chip")).to_have_text("strong")
    expect(day3).to_contain_text("Furosemide 40 mg IV (BID)")
    day4 = page.locator("[data-testid=day-grid] tr[data-day='4']")
    expect(day4.locator(".chip")).to_have_text("weak")
    expect(day4.locator(".challenge")).to_contain_text("What was being done on day 4")
    expect(page.locator("[data-section=physician_queries]")).to_contain_text('documents "confused"')
    expect(page.locator("body")).not_to_contain_text("encephalopathy")
    expect(page.locator("body")).not_to_contain_text("two-midnight")
    shot(page, "03_secondary_review")
    no_horizontal_scroll(page)

    # request type: guessed, then confirmed with one click
    expect(page.locator("#type-note")).to_contain_text("guessed")
    page.click("[data-type=denial]")
    expect(page.locator("#type-note")).to_have_text("confirmed")
    expect(page.locator("[data-section=lead] h3")).to_have_text("Day grid strength by day")

    # every fact clicks through to its source sentence
    day3.locator(".factlink", has_text="Unable to wean oxygen").click()
    dialog = page.locator("#source-dialog")
    expect(dialog).to_be_visible()
    expect(dialog.locator("mark")).to_have_text("Unable to wean oxygen to room air, remains on 2 L nasal cannula.")
    expect(dialog.locator("#source-title")).to_contain_text("Progress note (Ana Lee, MD")
    shot(page, "04_source_dialog")
    page.click("#source-close")
    expect(dialog).to_be_hidden()

    # decision panel: advisor picks, then a short PA comment appears
    page.click("[data-decision=Inpatient]")
    comment = page.locator("[data-testid=pa-comment]")
    expect(comment).to_contain_text("PA 2nd review: Inpatient.")
    assert len(comment.inner_text()) <= 250
    expect(page.locator(".charcount")).to_contain_text("characters")
    page.click("text=Full secondary review note")
    expect(page.locator("#full-note")).to_contain_text("Physician advisor determination: Inpatient")
    shot(page, "05_decision")

    page.click("text=Queue")
    row = page.locator("[data-testid=queue-table] tbody tr").first
    expect(row).to_contain_text("Testpatient, Alma")
    expect(row).to_contain_text("Brief ready")
    expect(row).to_contain_text("Inpatient")
    shot(page, "02_queue")


def test_call_screen_search_and_panels(page: Page) -> None:
    cid = create_testset_case(page, "c01")
    page.click("text=P2P call screen")
    expect(page).to_have_url(re.compile(f"#/case/{cid}/call$"))
    opening = page.locator("[data-testid=opening]")
    expect(opening).to_contain_text("72-year-old admitted 1/5 with acute on chronic systolic heart failure")
    expect(opening).to_contain_text("On day 3 (1/7) the patient still required: furosemide 40 mg IV (BID)")
    assert 2 <= opening.locator("p").count() <= 4

    # instant search, no AI, timed as the advisor experiences it (keystroke to results on screen)
    page.keyboard.press("/")
    expect(page.locator("#q")).to_be_focused()
    for query, must_show in [
        ("day 3", "Day 3"),
        ("oxygen", "nasal cannula"),
        ("PT", "contact guard assist"),
        ("discharge", "Discharged"),
    ]:
        page.fill("#q", "")
        t0 = time.monotonic()
        page.fill("#q", query)
        expect(page.locator("[data-testid=results]")).to_contain_text(must_show, timeout=3000)
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0, f"search '{query}' took {elapsed:.2f}s"
    page.fill("#q", "day 3")
    expect(page.locator("[data-testid=search-hit]").first).to_contain_text("Day 3")
    assert all("Day 3" in t for t in page.locator("[data-testid=search-hit] .hit-head").all_inner_texts())

    expect(page.locator("[data-testid=dbd-panel]")).to_contain_text("Last hospital-only care was day 3")
    expect(page.locator("[data-testid=function-panel]")).to_contain_text("contact guard assist")
    payer = page.locator("[data-testid=payer-panel]")
    expect(payer).to_contain_text("Harvard Pilgrim")
    expect(payer).not_to_contain_text("midnight")

    page.click("text=Reviewer quoted a guideline?")
    page.fill("#guideline", "- Requires IV diuretics\n- Requires telemetry for arrhythmia")
    page.click("#check-guideline")
    expect(page.locator("#guideline-out")).to_contain_text("Grid days: 1, 2, 3")
    expect(page.locator("#guideline-out")).to_contain_text("No grid fact addresses this.")

    page.fill("#ask-q", "What happened on day 3?")
    page.click("#ask-btn")
    expect(page.locator("#ask-out")).to_contain_text("Model not reachable")
    shot(page, "06_call_screen")
    no_horizontal_scroll(page)


def test_call_screen_medicare_two_midnight(page: Page) -> None:
    create_testset_case(page, "c02")
    page.click("text=P2P call screen")
    payer = page.locator("[data-testid=payer-panel]")
    expect(payer).to_contain_text("Midnights passed from arrival to discharge: 3")
    expect(payer).to_contain_text("Two-midnight expectation documented at the time of the admission decision")
    page.click("text=Reference: 42 CFR 412.3")
    expect(payer).to_contain_text("at least two midnights")
    shot(page, "07_call_screen_medicare")


def test_post_call_log_and_records(page: Page) -> None:
    create_testset_case(page, "c01")
    page.click("text=Post-call log")
    page.check("text=Asked about a specific day")
    page.select_option("#day-ch", "3")
    page.select_option("#outcome", "Overturned")
    toggle = page.locator(".accept-row", has_text="Day 3").first.locator("[data-accept]")
    toggle.click()
    expect(toggle).to_have_text("✓ Accepted")
    page.fill("#f-date_of_denial", "01/12/2025")
    page.fill("#f-final_determination", "Inpatient approved")
    shot(page, "08_post_call_form")
    page.click("text=Save log and build Excel row")
    table = page.locator("[data-testid=excel-row]")
    expect(table).to_be_visible()
    headers = table.locator("th").all_inner_texts()
    assert headers[0] == "Patient Name" and headers[-1] == "Additional Notes" and len(headers) == 17
    expect(table).to_contain_text("Overturned")
    expect(page.locator("#copy-row")).to_be_visible()
    shot(page, "09_excel_row")

    page.click("text=Records")
    expect(page.locator("[data-testid=access-table]")).to_contain_text("post-call log")
    expect(page.locator("[data-testid=access-table]")).to_contain_text(USER)
    page.click("[data-rtab=learning]")
    expect(page.locator("table")).to_contain_text("IV diuretics")
    expect(page.locator("table")).to_contain_text("1/1")
    page.click("[data-rtab=rejections]")
    expect(page.locator("table")).to_contain_text("two_midnight_wrong_payer")
    shot(page, "10_records")


def test_paste_fake_notes(page: Page) -> None:
    page.click("text=New case")
    page.click("[data-tab=paste]")
    page.fill("#pname", "Pasted, Fake")
    page.fill("#payer", "Cigna")
    page.fill("#arr", "2025-01-05T14:20")
    page.fill("#dc", "2025-01-08T12:00")
    page.fill(
        "#notes",
        "=== Progress note | Ana Lee, MD | 2025-01-07 09:00 ===\n"
        "Still vomiting with sips, not tolerating PO. Normal saline at 100 mL/hr.",
    )
    page.fill("#nurse", "Continued stay review please")
    shot(page, "11_new_case_paste")
    page.click("text=Create case and build brief")
    expect(page.locator("[data-testid=day-grid] tr[data-day='3'] .chip")).to_have_text("strong")
    expect(page.locator("h1")).to_have_text("Pasted, Fake")


def test_delete_case(page: Page) -> None:
    create_testset_case(page, "c05")
    page.once("dialog", lambda d: d.accept())
    page.click("#delete")
    expect(page.locator("h1")).to_have_text("Queue")
    expect(page.locator(".empty")).to_contain_text("No cases yet")


def test_monitoring_pill_in_queue(page: Page) -> None:
    create_testset_case(page, "c16")
    expect(page.locator("[data-section=lead] h3")).to_have_text("Today's hospital-only care and trend")
    page.check("#monitoring")
    page.click("[data-decision=Inpatient]")
    expect(page.locator("[data-testid=pa-comment]")).to_be_visible()
    page.click("text=Queue")
    expect(page.locator("[data-testid=queue-table]")).to_contain_text("Monitoring")


def test_narrow_window_has_no_horizontal_scroll(page: Page) -> None:
    create_testset_case(page, "c11")
    page.set_viewport_size({"width": 1000, "height": 800})
    no_horizontal_scroll(page)
    page.click("text=P2P call screen")
    expect(page.locator("[data-testid=function-panel]")).to_contain_text("two-person assist")
    no_horizontal_scroll(page)

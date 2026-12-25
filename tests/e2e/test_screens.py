"""End-to-end tests of every screen, driven in a real browser as an advisor would use them."""

from __future__ import annotations

import re
import time
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Page, Route, expect

from advisor_prep.storage import Store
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


def test_synthetic_dropdown_lists_hard_cases(page: Page) -> None:
    page.click("text=New case")
    expect(page.locator("[data-tab=testset]")).to_have_class(re.compile(r"\bon\b"))
    expect(page.get_by_text("Synthetic test case")).to_be_visible()
    ids = [text.split("—", 1)[0].strip() for text in page.locator("#tid option").all_inner_texts()]
    assert ids == [f"c{n:02d}" for n in range(1, 22)] + [f"h{n:02d}" for n in range(1, 13)]
    shot(page, "11a_new_case_hard_set")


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


def test_physiologic_scores_card(page: Page) -> None:
    create_testset_case(page, "c06")
    card = page.locator("[data-testid=scores-card]")
    expect(card).to_contain_text("No AKI stage by in-stay creatinine rise")
    expect(card).to_contain_text("down from 3.4")
    expect(card).to_contain_text("would be KDIGO stage 1")
    card.screenshot(path="test-results/screens/15_scores.png")
    # The card itself fits a phone-width window (the table scrolls inside its own wrapper if needed).
    page.set_viewport_size({"width": 390, "height": 800})
    assert card.evaluate("c => c.scrollWidth <= c.clientWidth + 1")


def test_lab_threshold_flags_on_scores_card(page: Page) -> None:
    create_testset_case(page, "c07")
    card = page.locator("[data-testid=scores-card]")
    flag = card.locator("[data-testid=lab-flag]")
    expect(flag).to_have_count(1)
    expect(flag).to_contain_text("Potassium 2.4 mmol/L")
    expect(flag).to_contain_text("below 2.5 mmol/L")
    expect(flag).to_contain_text("latest 3.4 mmol/L on Day 3")
    expect(card).to_contain_text("Not in the gathered record (so not shown as normal): lactate, sodium")
    card.screenshot(path="test-results/screens/16_lab_flags.png")
    page.set_viewport_size({"width": 390, "height": 800})
    assert card.evaluate("c => c.scrollWidth <= c.clientWidth + 1")


def test_sofa_column_on_septic_shock_case(page: Page) -> None:
    create_testset_case(page, "c21")
    card = page.locator("[data-testid=scores-card]")
    expect(card.locator("thead").first).to_contain_text("SOFA")
    expect(card).to_contain_text("SOFA ≥ 10")
    expect(card).to_contain_text("norepinephrine 0.14 mcg/kg/min (4)")
    expect(card).to_contain_text("FiO2 is never estimated")
    expect(card.locator("[data-testid=lab-flag]").first).to_contain_text("Lactate 4.6 mmol/L")
    card.screenshot(path="test-results/screens/17_sofa.png")
    page.set_viewport_size({"width": 390, "height": 800})
    assert card.evaluate("c => c.scrollWidth <= c.clientWidth + 1")


def test_pneumonia_condition_scores(page: Page) -> None:
    create_testset_case(page, "c03")
    card = page.locator("[data-testid=scores-card]")
    scores = card.locator("[data-testid=condition-score]")
    expect(scores).to_have_count(2)
    expect(card).to_contain_text("Shown because a physician documented pneumonia")
    expect(scores.nth(0)).to_contain_text("CURB-65 ≥ 1")
    expect(scores.nth(1)).to_contain_text("PSI ≥ 84")
    expect(scores.nth(1)).to_contain_text("class III or higher")
    expect(scores.nth(1)).to_contain_text("Unknown, not counted as normal: Nursing home resident")
    card.screenshot(path="test-results/screens/18_pneumonia_scores.png")
    page.set_viewport_size({"width": 390, "height": 800})
    assert card.evaluate("c => c.scrollWidth <= c.clientWidth + 1")


def test_gi_bleed_condition_score(page: Page) -> None:
    create_testset_case(page, "c09")
    card = page.locator("[data-testid=scores-card]")
    expect(card).to_contain_text("GI bleeding scores")
    score = card.locator("[data-testid=condition-score]")
    expect(score).to_have_count(1)
    expect(score).to_contain_text("Glasgow-Blatchford ≥ 7")
    expect(score).to_contain_text("Hemoglobin (female): 6.8 g/dL (6)")
    card.screenshot(path="test-results/screens/19_gi_bleed_scores.png")


def test_medicare_evidence_map_card(page: Page) -> None:
    create_testset_case(page, "c03")
    card = page.locator("[data-testid=medicare-map]")
    expect(card.locator("[data-testid=map-timeline]")).to_contain_text("1 midnight(s) in the hospital before the order")
    early = card.locator("[data-testid=map-item][data-item=expectation_at_admission]")
    expect(early.locator("[data-testid=map-status]")).to_have_text("Not documented")
    later = card.locator("[data-testid=map-item][data-item=expectation_later]")
    expect(later.locator("[data-testid=map-status]")).to_have_text("Documented later only")
    expect(later.locator("[data-testid=map-timing]")).to_have_text("written later")
    expect(card.locator("[data-testid=ma-points] li")).to_have_count(4)
    expect(card).not_to_contain_text(re.compile(r"\bmet\b", re.IGNORECASE))
    card.screenshot(path="test-results/screens/20_medicare_map.png")
    later.locator(".factlink").first.click()
    expect(page.locator("[data-testid=source-text]")).to_contain_text("expect stay beyond two midnights")
    page.click("#source-close")
    page.set_viewport_size({"width": 390, "height": 800})
    assert card.evaluate("c => c.scrollWidth <= c.clientWidth + 1")


def test_narrow_window_has_no_horizontal_scroll(page: Page) -> None:
    create_testset_case(page, "c11")
    # 800 px leaves margin: CI's Linux fonts are wider than macOS fonts, so a page that fits here can overflow there
    for width in (1000, 800):
        page.set_viewport_size({"width": width, "height": 800})
        page.click("text=Secondary review")
        no_horizontal_scroll(page)
        page.click("text=P2P call screen")
        expect(page.locator("[data-testid=function-panel]")).to_contain_text("two-person assist")
        no_horizontal_scroll(page)


def test_settings_custom_endpoint_and_live_build(page: Page, tmp_path: Path) -> None:
    import json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class FakeLLMHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            del format, args

        def do_GET(self) -> None:
            if self.path.endswith("/models"):
                body = json.dumps({"data": [{"id": "spark/Nemotron-Test"}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_response(404)
            self.end_headers()

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length))
            prompt = req["messages"][-1]["content"]
            if prompt == "Reply with OK.":
                content = "OK"
            elif "UR GAP ANALYSIS" in prompt:
                content = json.dumps(
                    {
                        "gaps": [
                            {
                                "gap": "Payer states patient could have been managed in observation.",
                                "gap_source": "UR-01",
                                "status": "DOCUMENTED",
                                "evidence": [{"text": "Furosemide 40 mg IV BID on Day 3.", "tag": "MED-03"}],
                                "other_support": [{"text": "Lactate 4.1 on Day 2.", "tag": "LAB-42"}],
                                "verify": "Confirm oxygen need on Day 3 with the attending.",
                            }
                        ],
                        "no_gaps_reason": "",
                    }
                )
            elif "MEDICARE EVIDENCE MAP" in prompt:
                content = json.dumps(
                    {
                        "items": [
                            {
                                "id": "expectation",
                                "status": "DOCUMENTED",
                                "evidence": [
                                    {
                                        "tag": "NOTE-02",
                                        "quote": "I expect this patient to require hospital care spanning at least "
                                        "two midnights for IV steroids and oxygen weaning.",
                                    }
                                ],
                                "verify": "",
                            },
                            {
                                "id": "history",
                                "status": "DOCUMENTED",
                                "evidence": [{"tag": "NOTE-01", "quote": "Long history of severe COPD."}],
                                "verify": "Ask about home oxygen use.",
                            },
                        ]
                    }
                )
            elif "Perform a prototype secondary review analysis" in prompt:
                content = (
                    "### Suggested Determination & Reasoning\n"
                    "AI suggestion: Inpatient based on documented Day 3 IV diuretics and oxygen need.\n\n"
                    "### Findings Suggesting Inpatient\n"
                    "- Day 3: Furosemide 40 mg IV (BID) [MED-03].\n"
                    "- Day 3: Lactate 4.1 [LAB-77].\n\n"
                    "### Findings Suggesting Observation / Lower Level of Care\n"
                    "- Day 4: No hospital-only care documented.\n\n"
                    "### Missing Information That Could Clarify or Upgrade Level of Care (Obs → Inpatient)\n"
                    "- Clarify physician rationale for continued inpatient monitoring on Day 4."
                )
            elif "Write a concise, phone-ready Peer-to-Peer" in prompt:
                content = (
                    "### 30–60 Second Spoken Opening\n"
                    "72-year-old admitted with acute on chronic systolic heart failure "
                    "requiring IV furosemide on Day 3."
                )
            elif "home oxygen" in prompt.lower():
                content = "There is not enough information in the available record about home oxygen baseline."
            else:
                facts = []
                if "Unable to wean oxygen" in prompt:
                    facts = [
                        {
                            "category": "IV medication",
                            "statement": "Furosemide 40 mg IV (BID)",
                            "quote": (
                                "Continue furosemide 40 mg IV BID today, potassium 3.2, "
                                "repleted with potassium chloride 20 mEq IV."
                            ),
                            "exact_value": {
                                "medication": "furosemide",
                                "dose": "40 mg",
                                "route": "IV",
                                "continuous": False,
                            },
                        }
                    ]
                content = json.dumps({"facts": facts})
            body = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

    llm_srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeLLMHandler)
    port = llm_srv.server_address[1]
    t = threading.Thread(target=llm_srv.serve_forever, daemon=True)
    t.start()
    try:
        expect(page.locator("[data-testid=ai-badge]")).to_have_text("Offline baseline")
        page.click("[data-nav=settings]")
        expect(page.locator("h1")).to_have_text("Settings")

        # Switch to custom endpoint, load models, test connection, save
        page.click("[data-provider-card=custom]")
        page.fill("#m-url", f"http://127.0.0.1:{port}")
        page.fill("#m-model", "")
        page.click("#load-models")
        expect(page.locator("[data-testid=model-status]")).to_contain_text("Found 1 model(s)")
        expect(page.locator("#m-model")).to_have_value("spark/Nemotron-Test")

        page.click("#test-model")
        expect(page.locator("[data-testid=model-status]")).to_contain_text("Connected in")
        thinking = page.locator("[data-testid=model-thinking]")
        expect(thinking).to_be_visible()
        expect(thinking).not_to_be_checked()
        thinking.check()
        expect(thinking).to_be_checked()
        shot(page, "12_settings")
        no_horizontal_scroll(page)

        page.click("#save-model")
        expect(page.locator("[data-testid=model-status]")).to_contain_text("Saved.")
        expect(page.locator("[data-testid=ai-badge]")).to_have_text("AI: Nemotron-Test")

        # Build a case using the newly saved custom endpoint
        create_testset_case(page, "c01")
        expect(page.locator("body")).to_contain_text("by llm:spark/Nemotron-Test")

        # Secondary review AI Assistant: preset review button + custom grounded question
        expect(page.locator("[data-testid=ai-review-panel]")).to_be_visible()
        page.click("[data-ai-preset=ai_review]")
        expect(page.locator("[data-testid=ai-result]")).to_contain_text("Findings Suggesting Inpatient")
        expect(page.locator("[data-testid=ai-result]")).to_contain_text("Docs checked:")
        # Citation check: verified tag is a clickable chip, an invented tag is flagged
        bar = page.locator("[data-testid=ai-citation-bar]")
        expect(bar).to_contain_text("1 tag verified")
        expect(bar).to_contain_text("LAB-77")
        expect(page.locator("[data-testid=cite-unknown]")).to_have_text("LAB-77 ⚠")
        page.locator("[data-testid=ai-result]").screenshot(path="test-results/screens/13_ai_citations.png")
        page.click(".cite[data-tag=MED-03]")
        expect(page.locator("[data-testid=source-text]")).to_contain_text("furosemide 40 mg IV BID, given 2025-01-07")
        page.click("#source-close")
        # UR gap analysis: structured gap card, verified chip, and the invented tag flagged for review
        page.click("[data-ai-preset=ur_gap_analysis]")
        expect(page.locator("[data-testid=ur-gap-summary]")).to_contain_text("1 gap")
        expect(page.locator("[data-testid=ur-gap-summary]")).to_contain_text("1 need your review")
        card = page.locator("[data-testid=ur-gap-card]")
        expect(card).to_contain_text("could have been managed in observation")
        expect(card.locator("[data-testid=ur-gap-status]")).to_have_text("Chart evidence addresses this gap")
        expect(card.locator("[data-testid=cite-unknown]")).to_have_text("LAB-42 ⚠")
        page.locator("[data-testid=ai-result]").screenshot(path="test-results/screens/14_ur_gaps.png")
        card.locator(".cite[data-tag=UR-01]").click()
        expect(page.locator("[data-testid=source-text]")).to_contain_text("Denial received from Harvard Pilgrim")
        page.click("#source-close")
        page.fill("[data-testid=ai-custom-q]", "Was the patient on home oxygen?")
        page.click("[data-testid=ai-custom-btn]")
        expect(page.locator("[data-testid=ai-result]")).to_contain_text("not enough information")

        # P2P Call Assistant: preset button works on the P2P call screen too
        page.click("text=P2P call screen")
        expect(page.locator("[data-testid=p2p-ai-panel]")).to_be_visible()
        page.click("[data-p2p-preset=p2p_script]")
        expect(page.locator("[data-testid=p2p-ai-result]")).to_contain_text("30–60 Second Spoken Opening")

        # Medicare evidence map: only offered for Medicare / MA; every quote checked by code
        page.click("text=Secondary review")
        expect(page.locator("[data-ai-preset=medicare_evidence_map]")).to_have_count(0)
        create_testset_case(page, "c02")
        page.click("[data-ai-preset=medicare_evidence_map]")
        summary = page.locator("[data-testid=map-ai-summary]")
        expect(summary).to_contain_text("6 items")
        items = page.locator("[data-testid=map-ai-item]")
        expect(items.first.locator("[data-testid=map-ai-status]")).to_have_text("Documented by the admission decision")
        expect(items.first.locator("[data-testid=map-timing]")).to_have_text("by the admission decision")
        expect(page.locator("[data-testid=ai-result]")).to_contain_text("Quote not found word for word in NOTE-01")
        expect(page.locator("[data-testid=ai-result]")).to_contain_text("The AI did not answer this item")
        page.locator("[data-testid=ai-result]").screenshot(path="test-results/screens/21_medicare_map_ai.png")

        # Switch back to offline baseline. The thinking switch stays on after a reload of Settings.
        page.click("[data-nav=settings]")
        expect(page.locator("[data-testid=model-thinking]")).to_be_checked()
        page.click("[data-provider-card=heuristic]")
        page.click("#save-model")
        expect(page.locator("[data-testid=ai-badge]")).to_have_text("Offline baseline")

        # Epic FHIR card on Settings + sandbox patient quick-picks on New case
        expect(page.locator("[data-testid=fhir-settings]")).to_be_visible()
        # Placeholder key file, so the test never depends on a real key being on this computer
        key_file = tmp_path / "placeholder-key.pem"
        key_file.write_text("placeholder, not a real key\n")
        page.fill("#f-client-id", "sandbox-test-client-id")
        page.fill("#f-key-path", str(key_file))
        page.click("#save-fhir")
        expect(page.locator("[data-testid=fhir-status]")).to_contain_text("Epic FHIR settings saved")
        page.click("[data-nav=new]")
        page.click("[data-tab=fhir]")
        link = page.locator("[data-testid=sandbox-patients-link]")
        expect(link).to_be_visible()
        expect(link).to_have_attribute("href", "https://fhir.epic.com/Documentation?docId=testpatients")
        expect(page.locator("[data-sandbox-pid='e0w0LEDCYtfckT6N.CkJKCw3']")).to_contain_text("203710")
        page.click("[data-sandbox-pid='e0w0LEDCYtfckT6N.CkJKCw3']")
        expect(page.locator("#pid")).to_have_value("e0w0LEDCYtfckT6N.CkJKCw3")
        # Submitting with no Patient ID shows the backup error box and re-enables the button
        page.fill("#pid", "")
        page.click("#new-submit")
        expect(page.locator("[data-testid=new-err]")).to_be_visible()
        expect(page.locator("#new-submit")).to_be_enabled()
        page.click("[data-sandbox-pid='e0w0LEDCYtfckT6N.CkJKCw3']")
        shot(page, "13_new_case_fhir")
    finally:
        llm_srv.shutdown()
        llm_srv.server_close()


def test_theme_switcher_sepia_and_dark(page: Page) -> None:
    switcher = page.locator("[data-testid=theme-switcher]")
    expect(switcher).to_be_visible()

    # Switch to dark mode from the top bar
    switcher.locator("[data-theme-choice=dark]").click()
    assert page.evaluate("document.documentElement.dataset.theme") == "dark"
    dark_bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
    assert dark_bg == "rgb(17, 22, 29)"

    # Reload preserves the selected theme
    page.reload()
    expect(page.locator("h1")).to_have_text("Queue")
    assert page.evaluate("document.documentElement.dataset.theme") == "dark"
    expect(switcher.locator("[data-theme-choice=dark]")).to_have_attribute("aria-pressed", "true")

    # Switch to sepia from Settings -> Appearance and verify sync
    page.click("[data-nav=settings]")
    appearance = page.locator("[data-testid=appearance-settings]")
    expect(appearance).to_be_visible()
    appearance.locator("[data-theme-choice=sepia]").click()
    assert page.evaluate("document.documentElement.dataset.theme") == "sepia"
    sepia_bg = page.evaluate("getComputedStyle(document.body).backgroundColor")
    assert sepia_bg == "rgb(212, 197, 171)"
    expect(switcher.locator("[data-theme-choice=sepia]")).to_have_attribute("aria-pressed", "true")
    no_horizontal_scroll(page)

    # Switch back to light
    switcher.locator("[data-theme-choice=light]").click()
    assert page.evaluate("document.documentElement.dataset.theme") == "light"


def seed_queue(tmp_path: Path, count: int, status: str = "ready") -> list[str]:
    """Bare queue rows written straight to the server's database; the last one is the newest."""
    store = Store(tmp_path / "e2e.sqlite3")
    ids = []
    for i in range(count):
        cid = store.create_case(
            created_by=USER,
            source="testset",
            patient_name=f"Queue, Patient{i}",
            mrn=f"SYN-{i}",
            encounter_id=None,
            payer="Harvard Pilgrim",
            nurse_message="",
            request_type="denial",
            bundle_json="{}",
        )
        store.update_case(cid, status=status, created_at=f"2025-01-01T{i // 3600:02d}:{i // 60 % 60:02d}:{i % 60:02d}")
        ids.append(cid)
    store.close()
    return ids


def set_case(tmp_path: Path, case_id: str, **fields: object) -> None:
    store = Store(tmp_path / "e2e.sqlite3")
    store.update_case(case_id, **fields)
    store.close()


def test_queue_show_more(page: Page, tmp_path: Path) -> None:
    seed_queue(tmp_path, 230)
    page.reload()
    rows = page.locator("[data-testid=queue-table] tbody tr")
    expect(rows).to_have_count(100)
    expect(page.locator(".pagehead .sub")).to_have_text("230 case(s)")
    expect(page.locator("[data-testid=shown-count]")).to_have_text("Showing 100 of 230")
    page.click("[data-testid=show-more]")
    expect(rows).to_have_count(200)
    expect(rows.nth(100).locator("a").first).to_be_focused()
    page.click("[data-testid=show-more]")
    expect(rows).to_have_count(230)
    expect(page.locator("[data-testid=show-more]")).to_have_count(0)
    shot(page, "21_queue_show_more")
    # leaving and coming back keeps the rows that were loaded
    page.click("text=New case")
    page.click("nav >> text=Queue")
    expect(rows).to_have_count(230)


@pytest.mark.breaks_network
def test_queue_poll_survives_offline_and_keeps_focus(page: Page, tmp_path: Path) -> None:
    building = seed_queue(tmp_path, 3, status="building")[-1]
    page.reload()
    row = page.locator(f"[data-testid=queue-table] tr[data-case='{building}']")
    expect(row).to_contain_text("Building")

    # unchanged polls leave the DOM and the keyboard focus alone
    row.locator("a").focus()
    page.evaluate("window.__row = document.querySelector('[data-testid=queue-table] tbody tr')")
    page.wait_for_timeout(2800)
    assert page.evaluate("window.__row.isConnected")
    expect(row.locator("a")).to_be_focused()

    page.context.set_offline(True)
    notice = page.locator("[data-testid=conn-lost]")
    expect(notice).to_be_visible(timeout=5000)
    set_case(tmp_path, building, status="ready")
    page.context.set_offline(False)
    expect(row).to_contain_text("Brief ready", timeout=5000)
    expect(row.locator("a", has_text="Review")).to_be_focused()  # repainted, focus restored
    expect(notice).to_be_hidden()


@pytest.mark.breaks_network
def test_poll_retries_while_the_server_is_failing(page: Page, tmp_path: Path) -> None:
    building = seed_queue(tmp_path, 1, status="building")[0]
    page.reload()
    expect(page.locator("[data-testid=queue-table]")).to_contain_text("Building")
    page.route("**/api/cases/*/status", lambda route: route.abort())  # no `online` event helps here
    expect(page.locator("[data-testid=conn-lost]")).to_be_visible(timeout=5000)
    page.unroute("**/api/cases/*/status")
    set_case(tmp_path, building, status="ready")
    expect(page.locator("[data-testid=queue-table]")).to_contain_text("Brief ready", timeout=15000)
    expect(page.locator("[data-testid=conn-lost]")).to_be_hidden()


def test_late_case_response_is_not_painted_on_another_screen(page: Page) -> None:
    cid = create_testset_case(page, "c01")
    page.click("nav >> text=Queue")
    expect(page.locator("[data-testid=queue-table]")).to_be_visible()

    held: list[Route] = []
    page.route(f"**/api/cases/{cid}", lambda route: held.append(route))
    page.locator("[data-testid=queue-table] a", has_text="Review").click()
    expect(page).to_have_url(re.compile(f"#/case/{cid}$"))
    page.wait_for_timeout(200)
    assert held, "the case request was not intercepted"
    # let the queue finish loading first, so nothing would paint over a late chart
    with page.expect_response(lambda r: r.url.split("?")[0].endswith("/api/cases")):
        page.click("nav >> text=Queue")
    page.wait_for_timeout(300)
    expect(page).to_have_url(re.compile("#/queue$"))
    with page.expect_response(f"**/api/cases/{cid}"):
        held[0].continue_()
    page.wait_for_timeout(500)
    expect(page.locator("[data-testid=day-grid]")).to_have_count(0)
    expect(page.locator("h1")).to_have_text("Queue")


@pytest.mark.breaks_network
def test_case_opened_offline_recovers(page: Page) -> None:
    cid = create_testset_case(page, "c01")
    page.click("nav >> text=Queue")
    expect(page.locator("[data-testid=queue-table]")).to_be_visible()
    page.context.set_offline(True)
    page.locator("[data-testid=queue-table] a", has_text="Review").click()
    expect(page.locator("[data-testid=unreachable]")).to_be_visible()
    expect(page.locator("#retry-load")).to_be_visible()
    page.context.set_offline(False)
    expect(page.locator("[data-testid=day-grid]")).to_be_visible()
    expect(page).to_have_url(re.compile(f"#/case/{cid}$"))

"""Gemini/Playwright loop: modes, no-progress guard, thin submit gate."""
import pytest

pytest.importorskip("playwright")

from gemini_playwright_loop import run_loop
from planner_mode_benchmark import FIXTURES, make_planner

TASK = {"submit_selector": "#submit", "critical_fields": [],
        "require_confirmation": True}


@pytest.fixture(scope="module")
def browser():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        yield b
        b.close()


def _run(browser, fixture, mode, imperfect=False, seed=1, task=None):
    page = browser.new_context().new_page()
    page.set_content(FIXTURES[fixture])
    result = run_loop(page, task or TASK,
                      make_planner(imperfect, seed), mode=mode)
    page.context.close()
    return result


@pytest.mark.parametrize("mode", ["single", "batch", "adaptive"])
@pytest.mark.parametrize("fixture", list(FIXTURES))
def test_perfect_planner_completes_all_fixtures(browser, fixture, mode):
    r = _run(browser, fixture, mode)
    assert r.completed, r.parked_reason
    assert r.actions_failed == 0


def test_batch_uses_fewer_calls_than_single_on_long_form(browser):
    single = _run(browser, "long_multipage", "single")
    batch = _run(browser, "long_multipage", "batch")
    assert single.completed and batch.completed
    assert batch.planner_calls < single.planner_calls / 3


def test_no_progress_guard_parks_true_loop(browser):
    page = browser.new_context().new_page()
    page.set_content(FIXTURES["short"])
    stuck = lambda info, task: [{"tool": "fill", "selector": "#nope",
                                 "value": "x"}]
    r = run_loop(page, TASK, stuck, mode="batch")
    page.context.close()
    assert not r.completed
    assert "no progress" in r.parked_reason
    assert r.rounds <= 6  # parks fast, does not spin


def test_guard_does_not_trip_on_long_legitimate_form(browser):
    r = _run(browser, "long_multipage", "single")
    assert r.completed
    assert r.rounds > 20  # many rounds, all progressing, never parked


def test_submit_gate_blocks_empty_critical_field(browser):
    task = dict(TASK, critical_fields=["#f0", "#missing_field"])
    r = _run(browser, "short", "batch", task=task)
    assert not r.completed
    assert r.gate_failures


def test_imperfect_planner_recovers_in_adaptive(browser):
    for fixture in FIXTURES:
        r = _run(browser, fixture, "adaptive", imperfect=True, seed=2)
        assert r.completed, f"{fixture}: {r.parked_reason}"

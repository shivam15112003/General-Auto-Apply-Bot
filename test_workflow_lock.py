#!/usr/bin/env python3
"""Workflow lock + 2026-12-28 policy tests. No browser/network/submission."""
from datetime import date, datetime, timezone

import application_identity  # installs lock + 2026-12-28 policy patch
import workflow_lock as wl
import job_criteria as jc

PASS = FAIL = 0


def case(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print("PASS", name)
    else:
        FAIL += 1
        print("FAIL", name, detail)


GOOD_ROW = {
    "title": "Robotics Perception Intern - Spring 2027",
    "company": "Example Robotics",
    "location": "Austin, TX",
    "url": "https://job-boards.greenhouse.io/examplerobotics/jobs/999000111",
    "season_or_start": "Spring 2027, January to May 2027",
    "degree_eligibility": "Master's students in robotics graduating in 2027",
    "work_authorization": "No citizenship or clearance restriction stated",
    "why_qualified": "Spring 2027 perception internship, master's eligible",
}
GOOD_TEXT = (
    "Robotics Perception Intern - Spring 2027, January to May 2027. "
    "Master's students eligible, graduating May 2027. ROS 2, Python, C++. "
    "F-1 CPT or OPT welcome. Posted 2026-12-20."
)
NOW = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)


def main():
    # lock detection
    case("lock: live main script blocked", wl.is_live_run(["general_auto_apply.py", "--forever"]))
    case("lock: supervisor blocked", wl.is_live_run(["run_bot_supervisor.py"]))
    case("lock: overnight blocked", wl.is_live_run(["overnight_runner.py"]))
    case("lock: -c import blocked", wl.is_live_run(["-c", "import general_auto_apply as g"]))
    case("lock: dry-run allowed", not wl.is_live_run(["general_auto_apply.py", "--dry-run"]))
    case("lock: help allowed", not wl.is_live_run(["general_auto_apply.py", "--help"]))
    case("lock: test script allowed", not wl.is_live_run(["test_workflow_lock.py"]))
    case("lock: pytest allowed", not wl.is_live_run(["pytest", "tests"]))
    case("lock: live_run_block empty in tests", wl.live_run_block() == "")

    # rejected companies: the 5 outside-workflow + cooldown
    for name in ("CareSource", "ID.me", "Vertiv", "Atlas Copco Group",
                 "Genesis AI", "Tesla", "Formlabs", "Trimble"):
        case(f"cooldown: {name} blocked", bool(wl.rejected_issue(name, now=NOW)))
    case("cooldown: fresh company allowed", wl.rejected_issue("Example Robotics", now=NOW) == "")
    case("cooldown: expires after 60 days",
         wl.rejected_issue("Vertiv", now=date(2027, 3, 1)) == "")

    # 30-day company window
    hist = [{"company": "Example Robotics", "status": "applied",
             "timestamp": "2026-12-20T10:00:00Z"}]
    case("window: second application blocked",
         bool(wl.company_window_issue("Example Robotics", history=hist, now=NOW)))
    case("window: other company allowed",
         wl.company_window_issue("Acme", history=hist, now=NOW) == "")
    case("window: after 30 days allowed",
         wl.company_window_issue("Example Robotics", history=hist,
                                 now=datetime(2027, 1, 25, tzinfo=timezone.utc)) == "")

    # Summer 2027 internships and internship term
    case("intern: Spring 2027 accepted",
         wl.internship_issue(GOOD_ROW["season_or_start"],
                             GOOD_ROW["title"]) == "")
    case("intern: CareSource Summer 2027 blocked",
         bool(wl.internship_issue("Summer 2027 program",
                                  "2027 Summer Internship Program - AI & Business Process Intern")))
    case("intern: ID.me Summer 2027 blocked",
         bool(wl.internship_issue("", "Summer 2027 - Data Scientist (New Grad)")))
    case("intern: Vertiv Summer 2027 blocked",
         bool(wl.internship_issue("", "AI Intern (Summer 2027)")))
    case("intern: Atlas Copco unnamed term blocked",
         bool(wl.internship_issue("", "Applications Engineer (AI) Intern")))
    case("intern: Spring from text accepted",
         wl.internship_issue("Spring 2027, January to May 2027",
                             "Robotics Intern") == "")

    # freshness + evergreen
    case("fresh: 8 days old allowed", wl.posting_age_issue("Posted 2026-12-20", now=NOW) == "")
    case("fresh: 53 days old blocked", bool(wl.posting_age_issue("Posted 2026-11-05", now=NOW)))
    case("fresh: text date blocked",
         bool(wl.posting_age_issue("Date posted: November 5, 2026", now=NOW)))
    case("fresh: missing date flagged only", not wl.posting_date_found("no date here"))
    case("evergreen: (Open) blocked", bool(wl.evergreen_issue("Software Engineer (Open), R57531")))
    case("evergreen: normal title allowed", wl.evergreen_issue("Robotics Software Engineer") == "")

    # full evaluate gate
    v = jc.evaluate(GOOD_TEXT, title=GOOD_ROW["title"], company="Example Robotics",
                    url=GOOD_ROW["url"], now=NOW)
    case("gate: good spring internship allowed", v["allowed"], str(v))
    v = jc.evaluate(GOOD_TEXT, title="AI Intern (Summer 2027)", company="Acme",
                    url="https://example.com/jobs/778899", now=NOW)
    case("gate: Summer 2027 rejected", not v["allowed"]
         and any("Summer 2027" in r for r in v["reasons"]), str(v))
    v = jc.evaluate("Summer 2027 Data Scientist New Grad role",
                    title="Summer 2027 - Data Scientist (New Grad)", company="ID.me",
                    url="https://example.com/jobs/778898", now=NOW)
    case("gate: ID.me blocked by cooldown", not v["allowed"]
         and any("cooldown" in r for r in v["reasons"]), str(v))
    v = jc.evaluate("Applications Engineer (AI) Intern role",
                    title="Applications Engineer (AI) Intern", company="Atlas Copco Group",
                    url="https://example.com/jobs/778897", now=NOW)
    case("gate: Atlas Copco intern blocked", not v["allowed"], str(v))
    v = jc.evaluate("Software Engineer (Open), R57531. Posted 2026-12-20.",
                    title="Software Engineer (Open), R57531", company="Acme",
                    url="https://example.com/jobs/778896", now=NOW)
    case("gate: evergreen rejected", not v["allowed"], str(v))
    v = jc.evaluate("Data Analyst. Posted 2026-11-05. " + GOOD_TEXT,
                    title="Data Analyst", company="Acme",
                    url="https://example.com/jobs/778895", now=NOW)
    case("gate: stale posting rejected", not v["allowed"]
         and any("days old" in r for r in v["reasons"]), str(v))
    v = jc.evaluate(GOOD_TEXT + " We are unable to sponsor visas.",
                    title=GOOD_ROW["title"], company="Example Robotics",
                    url=GOOD_ROW["url"] + "?v=2", now=NOW)
    case("gate: no-sponsorship rejected", not v["allowed"]
         and any("sponsor" in r for r in v["reasons"]), str(v))
    v = jc.evaluate(GOOD_TEXT, title=GOOD_ROW["title"], company="Example Robotics",
                    url=GOOD_ROW["url"] + "?v=3", history=hist, now=NOW)
    case("gate: same company within 30 days rejected", not v["allowed"]
         and any("30 days" in r for r in v["reasons"]), str(v))

    # discovery gate
    case("discovery: good spring row accepted", jc.discovery_row_issue(GOOD_ROW) == "")
    case("discovery: Summer 2027 row rejected",
         bool(jc.discovery_row_issue(dict(GOOD_ROW, title="Robotics Intern - Summer 2027",
                                          season_or_start="Summer 2027, June to August 2027",
                                          url="https://example.com/jobs/2"))))
    case("discovery: rejected company row blocked",
         bool(jc.discovery_row_issue(dict(GOOD_ROW, company="CareSource",
                                          url="https://example.com/jobs/3"))))

    print(f"\n{PASS}/{PASS + FAIL} passed")
    raise SystemExit(1 if FAIL else 0)


if __name__ == "__main__":
    main()

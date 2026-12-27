#!/usr/bin/env python3
"""Discovery-code tests: fake Gemini replies, no browser/API/submission.

Verifies the 2026-12-09 discovery rectification: robotics-first focuses,
evidence-required rows, capped-employer/senior/PhD/citizenship rejection,
all-list dedupe, season priority, and the hard daily cap counter.
Run: .venv/bin/python test_discovery_cases.py
"""
import json
from datetime import date
from pathlib import Path

import general_auto_apply as g
g.APPLY_REPORT_PATH = Path("/tmp/test_apply_report.md")
from job_criteria import (daily_cap_for, daily_cap_issue, discovery_row_issue,
                          kit_daily_submission_count)

CASES = []


def case(name, ok, detail=""):
    CASES.append((name, bool(ok)))
    print(("PASS" if ok else "FAIL"), name, detail)


class FakeApplicant:
    data = {"resume_summary": {"skills": ["ROS 2", "Python"], "experience": []}}

    def profile(self):
        return {"current_degree": "M.S. Robotics and Autonomous Systems (AI)",
                "current_university": "Arizona State University",
                "graduation_month": 5, "graduation_year": 2027,
                "visa_status": "F-1", "field_keywords": ["robotics"]}

    def work_auth(self):
        return {"is_international_student": True,
                "future_sponsorship_required": True}

    def preferences(self):
        return {"preferred_domains": ["robotics"], "search_location": "United States"}

    def answers(self):
        return {"willing_to_relocate": "Yes"}


GOOD = {
    "title": "Robotics Perception Intern - Spring 2027",
    "company": "Example Robotics",
    "location": "Austin, TX",
    "url": "https://job-boards.greenhouse.io/examplerobotics/jobs/999000111",
    "season_or_start": "Spring 2027, January to May 2027",
    "degree_eligibility": "Master's students in robotics graduating in 2027",
    "work_authorization": "No citizenship or clearance restriction stated",
    "why_qualified": "Spring 2027 perception internship, master's eligible",
}
SUMMER = dict(GOOD, title="Robotics Intern - Summer 2027",
              company="Summer Robotics",
              url="https://job-boards.greenhouse.io/summerrobotics/jobs/999000222",
              season_or_start="Summer 2027, June to August 2027",
              why_qualified="Summer 2027 robotics internship")


def row(**kw):
    r = dict(GOOD)
    r.update(kw)
    return r


def main():
    # --- row-level criteria gate ---
    case("row: proven spring robotics accepted", discovery_row_issue(GOOD) == "")
    case("row: missing evidence rejected",
         "evidence" in discovery_row_issue(row(season_or_start="")))
    case("row: senior rejected",
         "senior" in discovery_row_issue(row(title="Senior Robotics Engineer")))
    case("row: PhD rejected",
         bool(discovery_row_issue(row(title="PhD Research Intern"))))
    case("row: Skydio cap rejected",
         bool(discovery_row_issue(row(company="Skydio"))))
    case("row: Applied Intuition rejected",
         bool(discovery_row_issue(row(company="Applied Intuition"))))
    case("row: citizen-only rejected",
         bool(discovery_row_issue(row(
             work_authorization="Must be a U.S. citizen to apply"))))
    case("row: bachelor-only rejected",
         bool(discovery_row_issue(row(
             degree_eligibility="Bachelor's students only, undergraduates"))))
    case("row: unpaid rejected",
         bool(discovery_row_issue(row(why_qualified="Unpaid spring internship"))))

    # --- full discovery path with a fake Gemini reply ---
    prompts = []
    replies = [json.dumps({"jobs": [
        GOOD, SUMMER,
        row(title="Senior Autonomy Engineer", company="SeniorCo",
            url="https://job-boards.greenhouse.io/seniorco/jobs/999000333"),
        row(company="Waymo",
            url="https://job-boards.greenhouse.io/waymo/jobs/999000444"),
        row(title="ML Intern", company="NoEvidence AI", season_or_start="",
            url="https://job-boards.greenhouse.io/noevidence/jobs/999000555"),
        # Already submitted 2026-12-09: all-list dedupe must block it.
        row(title="Engineer I, Autonomy", company="Persona AI",
            url="https://jobs.ashbyhq.com/persona.ai/ee745d62-994c-4e13-9428-6a6b151f1dd7/application"),
    ]})]

    def fake_ask(prompt):
        prompts.append(prompt)
        return replies.pop(0) if replies else '{"jobs":[]}'

    jobs = g._ask_gemini_for_qualified_job_links(
        None, FakeApplicant(), set(), batch_number=1, batch_size=8, ask=fake_ask)
    titles = [j.title for j in jobs]
    case("discovery: only proven spring role kept",
         titles == [GOOD["title"]], str(titles))
    case("discovery: summer deferred behind spring",
         all("Summer" not in t for t in titles))
    case("discovery: evidence carried into description",
         bool(jobs) and "Spring 2027" in jobs[0].description)
    blob = "\n".join(prompts)
    case("prompt: robotics first, no generic junior-software focus",
         "robotics software, autonomy" in blob
         and "junior software, cloud" not in blob)
    case("prompt: hard daily cap stated, no-cap text gone",
         "15/day" in blob and "no daily submission cap" not in blob)
    case("prompt: CPT not claimed confirmed",
         "CPT approval is NOT confirmed" in blob
         and "full-time CPT is available" not in blob)
    case("prompt: evidence fields required",
         "season_or_start" in blob and "degree_eligibility" in blob
         and "work_authorization" in blob)
    case("prompt: capped employers excluded",
         "skydio" in blob and "applied intuition" in blob)

    # --- hard daily cap counter against real kit history ---
    from job_criteria import load_history_data
    kit, _hist_src, _hist_warn = load_history_data()
    assert kit is not None, _hist_warn
    print("history source:", _hist_src)
    used9 = kit_daily_submission_count(kit, date(2026, 12, 9))
    case("cap: 2026-12-09 kit count is 13", used9 == 13, str(used9))
    case("cap: Dec 2026 cap 15, Jan 2027 cap 10",
         daily_cap_for(date(2026, 12, 9)) == 15
         and daily_cap_for(date(2027, 1, 1)) == 10)
    fake_full = {"submitted": [
        {"date": "2026-12-10", "company": f"C{i}", "title": "T",
         "job_id": str(i), "status": "submitted"} for i in range(15)]}
    from datetime import datetime, timezone, timedelta
    dec10 = datetime(2026, 12, 10, 3, 0, tzinfo=timezone(timedelta(hours=-7)))
    case("cap: full day parks further submissions",
         "Daily cap reached" in daily_cap_issue(fake_full, now=dec10))
    case("cap: self-submit does not count",
         kit_daily_submission_count(
             {"submitted": [{"date": "2026-12-10", "job_id": "x",
                             "source": "self_submit", "status": "submitted"}]},
             date(2026, 12, 10)) == 0)

    failed = [c for c in CASES if not c[1]]
    print(f"\n{len(CASES)-len(failed)}/{len(CASES)} passed")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()

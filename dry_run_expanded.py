#!/usr/bin/env python3
"""Expanded dry-run across many ATS types. Stop before submit, always.

No submission, no account creation, no Gemini/API calls. Each target is
dedupe-checked and loop-observed; failures are mechanism evidence, fixes
must generalize (no one-site hacks).
"""
import json
import time
from collections import Counter
from pathlib import Path

import dry_run_forms as d

BASE = Path(__file__).resolve().parent
OUT = BASE / ".browser-runtime/dry_run_expanded_results.json"
R = "Shivam_technical_robotics.pdf"
A = "Shivam_technical_AI.pdf"

TARGETS = d.TARGETS + [
    dict(company="moss robotics", role="Spring '27 Intern - ML / Perception / Robotics",
         ats="Ashby", resume=R,
         url="https://jobs.ashbyhq.com/mossrobotics/d16d9e47-fc07-4e49-95dc-6a997421114c/application",
         eligibility="Spring 2027 ML/perception/robotics."),
    dict(company="Gecko Robotics", role="AI/Machine Learning Engineering Intern",
         ats="Ashby", resume=A,
         url="https://jobs.ashbyhq.com/gecko-robotics/c097505b-0a28-4a33-a917-268f463641e8",
         eligibility="Summer 2027; grad window Dec 2027-May 2028 (mechanics test)."),
    dict(company="Bayesian Health", role="Data Science Intern",
         ats="Ashby", resume=A,
         url="https://jobs.ashbyhq.com/bayesianhealth/4fc0701b-2fd3-4ee0-b39a-04c15e93b269",
         eligibility="Summer 2027, CPT/OPT explicitly open."),
    dict(company="Strava", role="Software Engineering Intern, AI/ML Data Products",
         ats="Ashby", resume=A,
         url="https://jobs.ashbyhq.com/strava/e4e04f82-bc91-4bc1-b775-85b2b2549023",
         eligibility="Summer 2027, May 2027 grad listed."),
    dict(company="Moloco", role="Machine Learning Engineer Intern (2027 Summer U.S.)",
         ats="Greenhouse", resume=A,
         url="https://job-boards.greenhouse.io/moloco/jobs/8220103003",
         eligibility="Summer 2027 ML."),
    dict(company="The Nuclear Company", role="Spring 2027 AI Applied Research Intern",
         ats="Greenhouse", resume=A,
         url="https://job-boards.greenhouse.io/thenuclearcompany/jobs/5391888008",
         eligibility="Spring 2027; returning-to-school wording (mechanics test)."),
    dict(company="Simbe Robotics", role="Robot Software Engineer Intern — Spring & Summer 2027",
         ats="Lever", resume=R,
         url="https://jobs.lever.co/SimbeRobotics/d91f42b9-50b8-4b5f-8daf-00281d7dd61c",
         eligibility="Spring/Summer 2027 robot software."),
    dict(company="Simbe Robotics", role="Hardware / Mechanical Engineering Intern — Spring & Summer 2027",
         ats="Lever", resume=R,
         url="https://jobs.lever.co/SimbeRobotics/715377a7-1dc0-41b9-8146-ac2d2d752ca3",
         eligibility="Spring/Summer 2027 (generalization re-test, same ATS)."),
    dict(company="Multiply Labs", role="Software Intern",
         ats="Lever", resume=R,
         url="https://jobs.lever.co/multiplylabs/8203fbb3-4d42-4f6a-ae64-f05c3dcf0e9b",
         eligibility="Robotics software intern."),
    dict(company="Toyota Research Institute", role="Robotics Intern, Prototyping and Research Operations",
         ats="Lever", resume=R,
         url="https://jobs.lever.co/tri/4f1efb39-385b-4ff9-8e82-1459a6b22628/apply",
         eligibility="Robotics intern (Lever apply-page variant)."),
    dict(company="Falcomm", role="AI/ML Software Engineer Graduate Intern",
         ats="Workable", resume=A,
         url="https://apply.workable.com/falcomm/j/41F139E6F7",
         eligibility="Spring 2027 graduate AI/ML."),
    dict(company="TMEIC", role="Intern - Applications, AI and Machine Learning (Spring 2027)",
         ats="Workable", resume=A,
         url="https://apply.workable.com/tmeic-corporation-americas/j/6FDBF2FD32/apply",
         eligibility="Spring 2027 AI/ML (Workable apply-page variant)."),
    dict(company="Rokt", role="Junior Software Engineer - Rokt Residency",
         ats="Workable", resume=A,
         url="https://apply.workable.com/rokt/j/616F2D0286",
         eligibility="Jan-May 2027 residency."),
    dict(company="Solidigm", role="2027 Graduate Software, Firmware & AI Engineering Internships",
         ats="SmartRecruiters", resume=A,
         url="https://jobs.smartrecruiters.com/Solidigm/744000147613769-2027-graduate-software-firmware-ai-engineering-internships-us",
         eligibility="2027 graduate AI/firmware."),
    dict(company="Western Digital", role="Spring 2027 Intern - Software Engineering",
         ats="SmartRecruiters", resume=A,
         url="https://jobs.smartrecruiters.com/westerndigital/744000162353069",
         eligibility="Spring 2027 software (BS wording; mechanics test)."),
    dict(company="Overland AI", role="Internship - Software Engineering",
         ats="Rippling", resume=R,
         url="https://ats.rippling.com/overland-ai/jobs/37dd9f44-cdb1-4e2e-98c5-800b9b8cb40e",
         eligibility="Robotics/autonomy software intern."),
    dict(company="NVIDIA", role="Software Engineering Intern, Simulation Technology - Summer 2027",
         ats="Workday", resume=R,
         url="https://nvidia.wd5.myworkdayjobs.com/en-US/nvidiaexternalcareersite/job/US-CA-Santa-Clara/Software-Engineering-Intern--Simulation-Technology---Summer-2027_JR2029531",
         eligibility="Summer 2027 robotics simulation."),
    dict(company="Motorola Solutions", role="2027 Software Engineering Summer Internship",
         ats="Workday", resume=A,
         url="https://motorolasolutions.wd5.myworkdayjobs.com/en-US/Careers/job/XMLNAME-2027-Software-Engineering-Summer-Internship_R68125",
         eligibility="Summer 2027; F1 CPT masters wording."),
    dict(company="moss inc", role="Spring '27 Intern – ML / Perception / Robotics",
         ats="Gem", resume=R,
         url="https://jobs.gem.com/moss-inc/am9icG9zdDqbIu-Bj_pR3QAv8YRyVo91",
         eligibility="Spring 2027 ML/perception/robotics (Gem board)."),
    dict(company="Andrenam", role="Perception Engineer Intern (Summer 2027)",
         ats="Gem", resume=R,
         url="https://jobs.gem.com/andrenam/am9icG9zdDrwkvbZ1U6wyYHQvIWC4p7e",
         eligibility="Summer 2027 perception (Gem generalization)."),
    dict(company="Nominal", role="Software Engineer - Internship (Summer 2027)",
         ats="Gem", resume=A,
         url="https://jobs.gem.com/nominal/am9icG9zdDqriogNmq5bb41RdlSlBulk",
         eligibility="Summer 2027 software."),
    dict(company="Commerzbank Poland", role="Data Engineer Intern - BDAA Big Data",
         ats="Breezy", resume=A,
         url="https://commerzbank-poland.breezy.hr/p/1bc5ec1b765c01-data-engineer-big-data/apply",
         eligibility="Breezy apply-page mechanics test."),
    dict(company="Southern States", role="Co-op Manufacturing Engineer - Spring 2027",
         ats="JazzHR", resume=R,
         url="https://southernstatesllc.applytojob.com/apply/jobs",
         eligibility="JazzHR board navigation test, Spring 2027 co-op listed."),
]


def main():
    started = time.time()
    driver = d.g.create_driver(headless=True, require_persistent_profile=True)
    results = []
    try:
        for i, target in enumerate(TARGETS, 1):
            print(f"\n=== [{i}/{len(TARGETS)}] {target['company']} "
                  f"[{target['ats']}] ===", flush=True)
            t0 = time.time()
            try:
                r = d.dry_run(driver, target)
            except Exception as exc:
                r = {**target, "error": f"{type(exc).__name__}: {str(exc)[:300]}",
                     "stopped_at": "error before submit (dry run)"}
            if r.get("error") and "Timeout" in str(r["error"]):
                # Wedged driver poisons every later job; recreate it so one
                # bad page cannot stall the whole night (recovery loop).
                try:
                    driver.quit()
                except Exception:
                    pass
                driver = d.g.create_driver(
                    headless=True, require_persistent_profile=True)
                r["driver_recreated_after_timeout"] = True
            r["seconds"] = round(time.time() - t0, 1)
            r["outcome"] = d.classify(r)
            results.append(r)
            print(f"[counts] applied: 0 | successful: 0 | "
                  f"tested: {len(results)}/{len(TARGETS)} | "
                  f"{r['outcome']} fields={r.get('fields_seen')} "
                  f"filled={len(r.get('filled') or [])} "
                  f"missing={r.get('missing_required_after_fill')} "
                  f"captcha={r.get('captcha')} time={r['seconds']}s",
                  flush=True)
            OUT.write_text(json.dumps(results, indent=1, default=str))
    finally:
        driver.quit()
    elapsed = time.time() - started
    by_ats = Counter(r["ats"] for r in results)
    outcomes = Counter(r["outcome"] for r in results)
    print("\n" + "=" * 70)
    print(f"[expanded summary] tested={len(results)} outcomes={dict(outcomes)} "
          f"elapsed={elapsed:.1f}s Gemini/API calls: 0")
    for ats in sorted(by_ats):
        rows = [r for r in results if r["ats"] == ats]
        print(f"[expanded] {ats}: n={len(rows)} "
              f"completed={sum(r['outcome']=='dry_run_completed' for r in rows)} "
              f"skipped={sum(r['outcome']=='skipped' for r in rows)} "
              f"failed={sum(r['outcome']=='failed' for r in rows)} "
              f"avg_s={sum(r['seconds'] for r in rows)/len(rows):.1f}")
    print("EXPANDED_DRY_RUN_DONE", OUT)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Terminal counts: applied/successful/skipped/failed/dry-run separation,
confirmation evidence, live counts line. No browser, no submission."""
import os
os.environ.setdefault("AUTO_APPLY_BROWSER_ONLY", "1")
import general_auto_apply as g
from pathlib import Path
g.APPLY_REPORT_PATH = Path("/tmp/test_apply_report.md")  # never pollute real report

fails = []
def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name, extra)
    if not cond:
        fails.append(name)

for k in g._RUN_REPORT:
    g._RUN_REPORT[k] = []

g.report_job_applied("Robotics Intern", "Acme", "https://example.com/jobs/11111",
                     confirmation="application received | https://example.com/confirmation")
g.report_job_skipped("ML Intern", "Beta", "https://example.com/jobs/22222", "dedupe")
g.report_job_failed("AI Intern", "Gamma", "https://example.com/jobs/33333", "upload_failed")
g.report_job_failed("Perception Intern", "Delta", "https://example.com/jobs/44444", "dry_run")
g.report_job_failed("Controls Intern", "Epsilon", "https://example.com/jobs/55555",
                    "submission_unconfirmed")
c = g.run_counts()
check("counts applied=1", c["applied"] == 1, str(c))
check("counts successful=1 (confirmation recorded)", c["successful"] == 1)
check("counts skipped=1", c["skipped"] == 1)
check("counts failed=1", c["failed"] == 1)
check("dry-run separate, not applied/successful/skipped",
      c["dry_run"] == 1 and c["applied"] == 1)
check("unconfirmed separate", c["submission_unconfirmed"] == 1)
line = g._counts_line()
check("live counts line has all user counts",
      all(k in line for k in ("applied:", "successful:", "skipped:", "failed:", "dry-run:")), line)
check("confirmation stored on applied row",
      "application received" in g._RUN_REPORT["applied"][0].get("confirmation", ""))
# duplicate outcome for same job upgrades, never double counts
g.report_job_skipped("Robotics Intern", "Acme", "https://example.com/jobs/11111", "late skip")
check("applied not downgraded/double-counted", g.run_counts()["applied"] == 1
      and g.run_counts()["skipped"] == 1)

print(f"\n{10 - len(fails)}/10 passed" if not fails else f"\nFAILURES: {fails}")
raise SystemExit(1 if fails else 0)

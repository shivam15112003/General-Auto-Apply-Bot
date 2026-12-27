"""Benchmark planner granularity: single vs batch vs adaptive.

Fixture forms of varying difficulty + scripted stub planners (perfect and
deliberately imperfect: wrong selectors / stale values). No API calls, no
live sites, no submissions. Run: python planner_mode_benchmark.py
"""
from __future__ import annotations

import random
import statistics

from gemini_playwright_loop import run_loop

CONFIRM = ("<h1>Thank you for applying</h1>"
           "<p>Your application submitted successfully.</p>")


def _page(body, script=""):
    return ("<html><body>" + body +
            f"<script>{script}</script></body></html>")


def _fields(prefix, n, kind="text"):
    return "".join(
        f"<label>{prefix} {i} <input id={prefix}{i} type={kind} required>"
        f"</label>" for i in range(n))


FIXTURES = {
    "short": _page(
        _fields("f", 4) +
        "<button id=submit onclick=\"document.body.innerHTML="
        f"'{CONFIRM}'\">Submit</button>"),
    "long_multipage": _page(
        "<div id=step></div><button id=next>Next</button>"
        "<button id=submit style='display:none'>Submit</button>",
        """
        let step = 0; const total = 4, per = 6;
        function render() {
          let h = '';
          for (let i = 0; i < per; i++)
            h += `<label>S${step}F${i} <input id=s${step}f${i} required></label>`;
          document.getElementById('step').innerHTML = h;
          document.getElementById('next').style.display =
            step < total - 1 ? '' : 'none';
          document.getElementById('submit').style.display =
            step < total - 1 ? 'none' : '';
        }
        render();
        document.getElementById('next').onclick = () => {
          if ([...document.querySelectorAll('input')].some(i => !i.value)) return;
          step++; render();
        };
        document.getElementById('submit').onclick = () => {
          if ([...document.querySelectorAll('input')].some(i => !i.value)) return;
          document.body.innerHTML = `%s`;
        };""" % CONFIRM),
    "combobox_heavy": _page(
        "".join(
            f"<label>Choice {i} <select id=c{i} required>"
            f"<option value=''>Pick</option><option value=a>A</option>"
            f"<option value=b>B</option></select></label>" for i in range(6))
        + _fields("t", 3)
        + "<button id=submit onclick=\""
          "if([...document.querySelectorAll('select,input')]"
          ".some(i=>!i.value))return;"
          f"document.body.innerHTML='{CONFIRM}'\">Submit</button>"),
    "validation_errors": _page(
        "<div id=err></div>"
        "<label>Email <input id=email type=email required></label>"
        "<label>Years <input id=years type=number required></label>"
        + _fields("v", 3)
        + "<button id=submit>Submit</button>",
        """
        document.getElementById('submit').onclick = () => {
          const e = document.getElementById('email').value;
          const y = document.getElementById('years').value;
          const errs = [];
          if (!e.includes('@')) errs.push('valid email required');
          if (!(+y >= 0 && +y <= 60)) errs.push('years out of range');
          if ([...document.querySelectorAll('input')].some(i => !i.value))
            errs.push('all fields required');
          if (errs.length) {
            document.getElementById('err').innerHTML =
              errs.map(x => `<div class=error>${x}</div>`).join('');
            return;
          }
          document.body.innerHTML = `%s`;
        };""" % CONFIRM),
    "dynamic_state": _page(
        "<label>Country <select id=country required>"
        "<option value=''>Pick</option><option value=us>US</option>"
        "<option value=in>India</option></select></label>"
        "<div id=extra></div>"
        "<label><input type=checkbox id=relocate> Relocate</label>"
        "<div id=extra2></div>"
        "<button id=submit>Submit</button>",
        """
        document.getElementById('country').onchange = e => {
          document.getElementById('extra').innerHTML = e.target.value
            ? '<label>State <input id=state required></label>' : '';
        };
        document.getElementById('relocate').onchange = e => {
          document.getElementById('extra2').innerHTML = e.target.checked
            ? '<label>When <input id=when required></label>' : '';
        };
        document.getElementById('submit').onclick = () => {
          if ([...document.querySelectorAll('input,select')]
              .some(i => i.required && !i.value)) return;
          document.body.innerHTML = `%s`;
        };""" % CONFIRM),
}

ANSWERS = {"email": "a@b.com", "years": "3", "country": "us",
           "state": "AZ", "when": "Jan 2027"}


def make_planner(imperfect=False, seed=0, error_rate=0.25):
    """Scripted Gemini stand-in: plan all visible unfilled fields + advance."""
    rng = random.Random(seed)

    def planner(info, task):
        actions = []
        for f in info["fields"]:
            if f["type"] in ("submit", "button", "hidden", "file"):
                continue
            if f["type"] == "checkbox":
                if f["value"] != "true":
                    actions.append({"tool": "check",
                                    "selector": f["selector"]})
                continue
            if str(f["value"]).strip():
                continue
            value = ANSWERS.get(f["id"], "x")
            if f["type"] == "select-one":
                opts = [o for o in f.get("options", []) if o]
                if value not in opts:
                    value = opts[0] if opts else value
            tool = "select" if f["type"] == "select-one" else "fill"
            actions.append({"tool": tool, "selector": f["selector"],
                            "value": value})
        buttons = {b["id"]: b for b in info["buttons"]}
        if not actions:
            if "submit" in buttons:
                actions.append({"tool": "click", "selector": "#submit"})
            elif "next" in buttons:
                actions.append({"tool": "click", "selector": "#next"})
            else:
                actions.append({"tool": "done"})
        elif "next" in buttons and not any(
                a["selector"] == "#next" for a in actions):
            actions.append({"tool": "click", "selector": "#next"})
        elif "submit" in buttons:
            actions.append({"tool": "click", "selector": "#submit"})

        if imperfect:
            corrupted = []
            for a in actions:
                a = dict(a)
                if rng.random() < error_rate and a["tool"] != "done":
                    kind = rng.choice(["selector", "value"])
                    if kind == "selector":
                        a["selector"] = a["selector"] + "_stale"
                    elif a["tool"] in ("fill", "select"):
                        a["value"] = "WRONG!!" if a["tool"] == "select" \
                            else a["value"]
                        if a["selector"] == "#email":
                            a["value"] = "not-an-email"
                        if a["selector"] == "#years":
                            a["value"] = "999"
                corrupted.append(a)
            actions = corrupted
        return actions

    return planner


def run_benchmark(seeds=(1, 2, 3)):
    from playwright.sync_api import sync_playwright

    rows = []
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        for fixture, html in FIXTURES.items():
            for quality in ("perfect", "imperfect"):
                for mode in ("single", "batch", "adaptive"):
                    runs = []
                    for seed in (seeds if quality == "imperfect" else (0,)):
                        page = browser.new_context().new_page()
                        page.set_content(html)
                        task = {"submit_selector": "#submit",
                                "critical_fields": [],
                                "require_confirmation": True}
                        r = run_loop(page, task,
                                     make_planner(quality == "imperfect",
                                                  seed),
                                     mode=mode)
                        runs.append(r)
                        page.context.close()
                    rows.append({
                        "fixture": fixture, "quality": quality, "mode": mode,
                        "completed": sum(r.completed for r in runs),
                        "of": len(runs),
                        "calls": statistics.mean(r.planner_calls
                                                 for r in runs),
                        "failed_actions": statistics.mean(
                            r.actions_failed for r in runs),
                        "parked": sum(bool(r.parked_reason) for r in runs),
                        "seconds": statistics.mean(r.wall_seconds
                                                   for r in runs),
                    })
        browser.close()
    return rows


def main():
    rows = run_benchmark()
    print(f"{'fixture':<18}{'planner':<11}{'mode':<10}{'done':<7}"
          f"{'calls':<8}{'failed':<8}{'parked':<8}{'sec':<6}")
    for r in rows:
        print(f"{r['fixture']:<18}{r['quality']:<11}{r['mode']:<10}"
              f"{r['completed']}/{r['of']:<5}{r['calls']:<8.1f}"
              f"{r['failed_actions']:<8.1f}{r['parked']:<8}{r['seconds']:<6.2f}")
    print("\nTotals by mode:")
    for mode in ("single", "batch", "adaptive"):
        sel = [r for r in rows if r["mode"] == mode]
        done = sum(r["completed"] for r in sel)
        total = sum(r["of"] for r in sel)
        calls = sum(r["calls"] * r["of"] for r in sel)
        print(f"  {mode:<10} completed {done}/{total}  "
              f"planner calls {calls:.0f}  "
              f"parked {sum(r['parked'] for r in sel)}")


if __name__ == "__main__":
    main()

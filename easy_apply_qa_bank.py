#!/usr/bin/env python3
"""
Easy Apply Q&A Bank — persistent answer store for LinkedIn screening questions.

2026 research conclusion: no static catalog covers every screening question
(employers add their own per-job), so the bank uses TWO layers:

  1. **Seeded answers**  — ~50 high-frequency LinkedIn screening questions
     with reasonable defaults derived from applicant.json. Question keys
     are normalized (lowercase, punctuation stripped) so semantically
     identical phrasings hit the same entry.
  2. **Auto-extend**     — every time Gemini answers a novel question OR
     morning triage records a manual answer, the (q_norm → answer) pair is
     persisted to others/easy_apply_qa_bank.json. The bank becomes
     strictly smarter every run.

Lookup uses fuzzy match:
  - Exact normalized match → return
  - Substring containment → return (handles "How many years of Python? *" matching "years of python")
  - Token-overlap ≥0.7 → return (handles paraphrases)

API:
  load_bank()                       → dict[str, str]
  save_bank(bank)                   → None
  lookup(question, *, kind='') -> str | None
  record(question, answer, *, source='runtime')
  bootstrap_from_applicant(applicant) → seeds bank if it's empty

Free; pure stdlib + JSON.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Iterable

_BASE_DIR = Path(__file__).resolve().parent
_BANK_PATH = _BASE_DIR / "others" / "easy_apply_qa_bank.json"

# Module-level cache so callers can hit lookup() repeatedly without re-reading.
_BANK_CACHE: dict | None = None


# ── Normalization ──────────────────────────────────────────────────────────
_PUNCT_RE = re.compile(r"[?!.,;:()\[\]{}\"'`*]+")
_WS_RE = re.compile(r"\s+")


def _norm(q: str) -> str:
    """Lowercase, strip punctuation, collapse whitespace, drop common stopwords."""
    if not q:
        return ""
    s = _PUNCT_RE.sub(" ", str(q).lower()).strip()
    s = _WS_RE.sub(" ", s)
    return s


def _tokens(q: str) -> list[str]:
    return [t for t in _norm(q).split() if t]


# ── File I/O ───────────────────────────────────────────────────────────────
def load_bank() -> dict[str, str]:
    """Read others/easy_apply_qa_bank.json. Returns empty dict on first run."""
    global _BANK_CACHE
    if _BANK_CACHE is not None:
        return _BANK_CACHE
    if not _BANK_PATH.exists():
        _BANK_CACHE = {}
        return _BANK_CACHE
    try:
        data = json.loads(_BANK_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            _BANK_CACHE = {str(k): str(v) for k, v in data.items() if v}
        else:
            _BANK_CACHE = {}
    except Exception:
        _BANK_CACHE = {}
    return _BANK_CACHE


def save_bank(bank: dict[str, str]) -> None:
    """Write the bank atomically. Updates the in-memory cache."""
    global _BANK_CACHE
    _BANK_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = _BANK_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(bank, ensure_ascii=False, indent=2,
                              sort_keys=True), encoding="utf-8")
    tmp.replace(_BANK_PATH)
    _BANK_CACHE = dict(bank)


# ── Lookup ─────────────────────────────────────────────────────────────────
# Anchor keywords carry strong semantic signal — when both the question
# and a bank key share an anchor, that's enough to match even if the
# overall token-overlap is low (e.g. "Will you need sponsorship?" only
# overlaps the bank entry on the word "sponsorship" itself, but that
# anchor uniquely identifies the topic).
_ANCHOR_KEYWORDS = frozenset({
    "sponsorship", "visa", "h1b", "h-1b", "opt", "cpt",
    "authorized", "authorization", "citizen", "citizenship",
    "relocate", "relocation", "onsite", "hybrid", "remote",
    "salary", "compensation", "pay", "wage", "hourly",
    "notice", "start",
    "gender", "race", "ethnicity", "hispanic", "latino",
    "disability", "veteran",
    "gpa",
    "graduation", "degree", "bachelor", "master", "phd",
    "linkedin", "github", "portfolio", "website",
    "felony", "convicted", "background",
    "accommodation", "accommodations",
    "transportation", "commute",
    "linkedin", "indeed", "glassdoor",
    "age", "older",
    "former", "current", "previous",
    "phone", "email", "address",
})


def lookup(question: str, *, kind: str = "") -> str | None:
    """Best-effort answer lookup. Four tiers:
        1. exact normalized match
        2. either-direction substring containment
        3. anchor-keyword match (q + key share a strong-signal word)
        4. ≥55% token-overlap (Jaccard) match
    Returns None if no candidate scores well enough."""
    if not question:
        return None
    bank = load_bank()
    if not bank:
        return None
    q_norm = _norm(question)
    if not q_norm:
        return None
    # 1. exact
    if q_norm in bank:
        return bank[q_norm]
    # 2. substring containment (either way)
    for k, v in bank.items():
        if not k or not v or k.startswith("_meta:"):
            continue
        if k in q_norm or q_norm in k:
            return v
    # 3. anchor-keyword match — pick the bank key with the LARGEST set of
    # shared anchors. Ties broken by Jaccard. Only fires when ≥1 anchor
    # is shared — generic questions don't trigger this tier.
    q_toks = set(_tokens(question))
    q_anchors = q_toks & _ANCHOR_KEYWORDS
    if q_anchors:
        best_key = ""
        best_anchors = 0
        best_jacc = 0.0
        for k, v in bank.items():
            if not k or not v or k.startswith("_meta:"):
                continue
            k_toks = set(_tokens(k))
            shared_anchors = q_anchors & k_toks & _ANCHOR_KEYWORDS
            if not shared_anchors:
                continue
            # Tie-break by Jaccard so close paraphrases beat distant ones.
            jacc = (len(q_toks & k_toks)
                    / max(1, len(q_toks | k_toks)))
            if (len(shared_anchors) > best_anchors
                    or (len(shared_anchors) == best_anchors and jacc > best_jacc)):
                best_anchors = len(shared_anchors)
                best_jacc = jacc
                best_key = k
        if best_key:
            return bank[best_key]
    # 4. token-overlap (Jaccard, lowered threshold)
    if not q_toks:
        return None
    best_key = ""
    best_overlap = 0.0
    for k, v in bank.items():
        if k.startswith("_meta:") or not v:
            continue
        k_toks = set(_tokens(k))
        if not k_toks:
            continue
        union = len(q_toks | k_toks)
        if union == 0:
            continue
        jacc = len(q_toks & k_toks) / union
        if jacc > best_overlap:
            best_overlap = jacc
            best_key = k
    if best_overlap >= 0.55 and best_key:
        return bank[best_key]
    return None


# ── Persist ────────────────────────────────────────────────────────────────
def record(question: str, answer: str, *, source: str = "runtime") -> None:
    """Save (question → answer) to the bank. Idempotent.

    `source` is just metadata (runtime / triage / seed / gemini) — kept as
    a sibling key for debugging without breaking the simple dict shape."""
    if not question or not answer:
        return
    q_norm = _norm(question)
    if not q_norm:
        return
    bank = load_bank()
    # Already there? Skip unless the new answer is materially different.
    if q_norm in bank and bank[q_norm].strip() == answer.strip():
        return
    bank[q_norm] = answer.strip()
    # Source metadata under a parallel "_meta:<slug>" key — easy to ignore
    # in lookup() because all _meta:* keys start with the literal prefix.
    bank[f"_meta:{q_norm}"] = source
    save_bank(bank)


# ── Bootstrap (seed common questions from applicant.json) ──────────────────
_SEED_TEMPLATES: list[tuple[str, str]] = [
    # Work authorization
    ("are you legally authorized to work in the united states",
     "{auth_us}"),
    ("authorized to work in the us",
     "{auth_us}"),
    ("right to work in the united states",
     "{auth_us}"),
    ("will you now or in the future require sponsorship",
     "{needs_sponsorship}"),
    ("require visa sponsorship",
     "{needs_sponsorship}"),
    ("require sponsorship for employment visa status",
     "{needs_sponsorship}"),
    ("are you a us citizen",
     "{is_us_citizen}"),
    # Demographics (kept conservative; defaults from applicant.json)
    ("what is your gender",
     "{gender}"),
    ("gender identity",
     "{gender}"),
    ("race ethnicity",
     "{race}"),
    ("are you hispanic or latino",
     "No"),
    ("disability status",
     "{disability}"),
    ("veteran status",
     "{veteran}"),
    # Location / relocation
    ("are you willing to relocate", "Yes"),
    ("willing to work onsite", "Yes"),
    ("willing to work hybrid", "Yes"),
    ("are you currently located in", "Yes"),
    ("what is your current location", "{location}"),
    ("city of residence", "{city}"),
    ("country of residence", "{country}"),
    ("state of residence", "{state}"),
    ("zip code", "{zip}"),
    ("postal code", "{zip}"),
    # Compensation
    ("what are your salary expectations", "Negotiable"),
    ("expected salary", "Negotiable"),
    ("desired salary", "Negotiable"),
    ("salary range", "Negotiable"),
    ("hourly rate", "Negotiable"),
    # Notice / start date
    ("notice period", "2 weeks"),
    ("when can you start", "Two weeks after offer acceptance"),
    ("earliest start date", "Two weeks after offer acceptance"),
    ("available start date", "Two weeks after offer acceptance"),
    # Education
    ("highest level of education", "{degree_level}"),
    ("do you have a bachelor", "Yes"),
    ("do you have a master", "No"),
    ("do you have a phd", "No"),
    ("do you have a doctorate", "No"),
    ("graduation year", "{grad_year}"),
    ("expected graduation", "{grad_month_year}"),
    ("what is your gpa", "{gpa}"),
    # Contact
    ("first name", "{first_name}"),
    ("last name", "{last_name}"),
    ("email address", "{email}"),
    ("phone number", "{phone}"),
    ("mobile phone", "{phone}"),
    ("linkedin profile", "{linkedin_url}"),
    ("github profile", "{github_url}"),
    ("portfolio url", "{portfolio_url}"),
    ("personal website", "{portfolio_url}"),
    # Skill / technology experience (user 2026-06-10: "I have worked with
    # LLMs" — Gemini answered No on a live Easy Apply; these are facts from
    # the user's MS Robotics & AI background, answered Yes deterministically
    # so they never reach Gemini again).
    ("have you worked with llms", "Yes"),
    ("have you worked with large language models", "Yes"),
    ("experience with llms", "Yes"),
    ("experience with large language models", "Yes"),
    ("experience working with llm", "Yes"),
    ("have you worked with generative ai", "Yes"),
    ("experience with generative ai", "Yes"),
    ("experience with machine learning", "Yes"),
    ("have you worked with machine learning", "Yes"),
    ("experience with python", "Yes"),
    # Misc
    ("how did you hear about this position", "LinkedIn"),
    ("how did you hear about us", "LinkedIn"),
    ("are you 18 years of age or older", "Yes"),
    ("can you commute", "Yes"),
    ("do you have reliable transportation", "Yes"),
    ("are you a current or former employee", "No"),
    ("have you ever been convicted of a felony", "No"),
    ("do you require any accommodations", "No"),
    ("are you currently employed", "No"),
]


def _profile_facts(applicant: dict) -> dict[str, str]:
    """Pull the substitution values for seed templates from applicant.json."""
    prof = (applicant or {}).get("profile") or {}
    wa = (applicant or {}).get("work_authorization") or {}
    eeo = (applicant or {}).get("eeo") or (applicant or {}).get("voluntary_disclosure") or {}
    compl = (applicant or {}).get("compliance") or {}
    # Citizenship & sponsorship — defensive defaults for an F-1 student
    auth_us = (compl.get("authorized_to_work_us")
               or wa.get("authorized_to_work")
               or "Yes")
    needs_sponsorship = (compl.get("requires_sponsorship")
                          or wa.get("requires_sponsorship")
                          or ("Yes" if wa.get("is_international_student") else "No"))
    is_us_citizen = ("Yes" if (compl.get("us_person") is True
                                or (prof.get("citizenship") or "").lower() in ("united states", "usa", "us"))
                      else "No")
    return {
        "auth_us": str(auth_us),
        "needs_sponsorship": str(needs_sponsorship),
        "is_us_citizen": is_us_citizen,
        "gender": prof.get("gender") or "Prefer not to say",
        "race": prof.get("race_ethnicity") or "Prefer not to say",
        "disability": prof.get("disability_status") or "No",
        "veteran": prof.get("veteran_status") or "No",
        "location": (f"{prof.get('city','')}, {prof.get('state','')}").strip(", "),
        "city": prof.get("city") or "",
        "state": prof.get("state") or "",
        "country": prof.get("country") or "United States",
        "zip": prof.get("zip_code") or "",
        "degree_level": (prof.get("current_degree") or "").split(" in ")[0] or "Master's",
        "grad_year": str(prof.get("graduation_year") or ""),
        "grad_month_year": (f"{prof.get('graduation_month','')}/{prof.get('graduation_year','')}").strip("/"),
        "gpa": prof.get("gpa") or "",
        "first_name": prof.get("first_name") or (prof.get("name") or "").split(" ")[0],
        "last_name": prof.get("last_name") or (prof.get("name") or "").split(" ")[-1],
        "email": prof.get("email") or "",
        "phone": prof.get("phone") or "",
        "linkedin_url": prof.get("linkedin_url") or "",
        "github_url": prof.get("github_url") or "",
        "portfolio_url": prof.get("portfolio_url") or "",
    }


def bootstrap_from_applicant(applicant: dict, *, overwrite: bool = False) -> int:
    """Seed the bank from applicant.json. Returns number of new entries.

    By default does NOT overwrite existing entries — the user might have
    customized an answer via triage that we don't want to clobber. Pass
    `overwrite=True` to force a fresh seed (e.g. after editing applicant.json)."""
    facts = _profile_facts(applicant)
    bank = load_bank()
    added = 0
    for q_norm, tpl in _SEED_TEMPLATES:
        if not overwrite and q_norm in bank:
            continue
        try:
            ans = tpl.format(**facts)
        except Exception:
            continue
        ans = ans.strip()
        if not ans:
            continue
        bank[q_norm] = ans
        bank.setdefault(f"_meta:{q_norm}", "seed")
        added += 1
    if added:
        save_bank(bank)
    return added


# ── CLI ────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    sub.add_parser("list")
    s_boot = sub.add_parser("bootstrap")
    s_boot.add_argument("--overwrite", action="store_true")
    s_look = sub.add_parser("lookup")
    s_look.add_argument("question")
    s_rec = sub.add_parser("record")
    s_rec.add_argument("question")
    s_rec.add_argument("answer")
    args = ap.parse_args()
    if args.cmd == "bootstrap":
        applicant_path = _BASE_DIR / "applicant.json"
        applicant = (json.loads(applicant_path.read_text(encoding="utf-8"))
                      if applicant_path.exists() else {})
        n = bootstrap_from_applicant(applicant, overwrite=args.overwrite)
        print(f"Seeded {n} entries → {_BANK_PATH}")
    elif args.cmd == "list":
        bank = load_bank()
        for k, v in sorted(bank.items()):
            if k.startswith("_meta:"):
                continue
            print(f"  {k!r}\n    → {v!r}")
        print(f"\n{sum(1 for k in bank if not k.startswith('_meta:'))} entries")
    elif args.cmd == "lookup":
        a = lookup(args.question)
        print(repr(a))
    elif args.cmd == "record":
        record(args.question, args.answer, source="cli")
        print("recorded")
    else:
        ap.print_help()

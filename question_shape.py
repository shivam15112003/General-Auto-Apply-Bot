#!/usr/bin/env python3
"""
Question Shape Classifier — pre-classify form questions before asking an LLM.

Research (2026): structured-output prompts and shape-constrained answers
materially reduce LLM hallucination on form fields. The single biggest
win: classify "is this question Yes/No, numeric, date, short text, or
long text?" BEFORE the LLM is asked, then constrain the answer space.

Shapes:
  yesno      → reply MUST be "Yes" or "No"
  numeric    → reply MUST be digits only (optionally with leading +/-)
  date       → reply MUST match MM/DD/YYYY
  text_short → reply MUST be ≤80 chars, single line
  text_long  → reply MUST be ≤1000 chars (essays, cover-letter Qs)
  choice     → reply MUST match one of the provided option labels

Detection signals:
  - Field input kind (input type=number → numeric)
  - Field input kind (textarea → text_long)
  - Field input kind (date / type=date → date)
  - Question label patterns ("how many years..." → numeric; "are you..." → yesno)
  - Available options (radios/selects with Yes/No labels → yesno)

Used by:
  - easy_apply_driver._ask_gemini_for_answer (constrains the prompt + validates)
  - external_apply_som SOM prompts (informs the FIELD INDEX section)
"""
from __future__ import annotations

import re
from typing import Optional

# ── Shape constants ───────────────────────────────────────────────────────
YESNO = "yesno"
NUMERIC = "numeric"
DATE = "date"
TEXT_SHORT = "text_short"
TEXT_LONG = "text_long"
CHOICE = "choice"

ALL_SHAPES = (YESNO, NUMERIC, DATE, TEXT_SHORT, TEXT_LONG, CHOICE)


# ── Heuristics ────────────────────────────────────────────────────────────
_YESNO_LABEL_PATTERNS = (
    "are you ", "do you ", "have you ", "can you ", "will you ", "would you ",
    "is your ", "is this ", "is it ", "did you ", "were you ",
    "authorized", "willing", "able to", "agree to", "consent to",
    "comfortable with", "available to",
)
_NUMERIC_LABEL_PATTERNS = (
    "how many ", "how much ", "number of ", "years of ", "years",
    "rate", "salary", "compensation", "gpa", "score",
    "expected", "desired", "minimum", "maximum",
)
_DATE_LABEL_PATTERNS = (
    "date of birth", "dob", "birthday", "birthdate",
    "start date", "end date", "graduation date", "available from",
    "earliest start", "from date", "to date",
)
# Long-answer triggers — same list as essay drafter so the two stay aligned.
_LONG_ANSWER_PATTERNS = (
    "tell us", "tell me", "describe", "explain", "why ", "what ",
    "how would you", "share", "elaborate", "discuss",
    "cover letter", "personal statement", "essay", "additional information",
    "anything else", "your experience with",
)

_YESNO_OPTION_SETS = (
    frozenset({"yes", "no"}),
    frozenset({"yes", "no", "prefer not to say"}),
    frozenset({"yes", "no", "n/a"}),
    frozenset({"true", "false"}),
)


def _norm(s: str) -> str:
    return re.sub(r"[?!.,;:()\[\]{}\"'`*]+", " ",
                   str(s or "").lower()).strip()


def classify(*, label: str = "", kind: str = "",
             input_type: str = "", options: list[str] | None = None,
             max_length: int = 0,
             ) -> str:
    """Return the most likely shape for this question. Highest-confidence
    signals win — field kind/input type are checked first because they're
    set by the form's author; label heuristics second; options third."""
    kind = (kind or "").lower().strip()
    input_type = (input_type or "").lower().strip()
    label = (label or "").strip()
    label_norm = _norm(label)
    opts = [o for o in (options or []) if o]
    # ── 1. Field kind / input type (strongest signal) ──
    if kind == "textarea" or input_type == "textarea":
        # Textareas are usually long-answer, but very short labels
        # ("Comments", "Notes") can still be short.
        if len(label) >= 20 or any(p in label_norm for p in _LONG_ANSWER_PATTERNS):
            return TEXT_LONG
        return TEXT_SHORT
    if input_type in ("number", "tel", "range") or kind == "number":
        return NUMERIC
    if input_type == "date" or kind == "date":
        return DATE
    if kind in ("radio", "checkbox"):
        if opts:
            opt_norm = frozenset(o.strip().lower() for o in opts)
            if any(opt_norm <= s or s <= opt_norm for s in _YESNO_OPTION_SETS):
                return YESNO
        return CHOICE
    if kind == "select":
        if opts:
            opt_norm = frozenset(o.strip().lower() for o in opts)
            if any(opt_norm <= s or s <= opt_norm for s in _YESNO_OPTION_SETS):
                return YESNO
        return CHOICE
    # ── 2. Label patterns (second-strongest signal) ──
    if any(p in label_norm for p in _DATE_LABEL_PATTERNS):
        return DATE
    if any(p in label_norm for p in _NUMERIC_LABEL_PATTERNS):
        # "Years" alone is ambiguous — only call it numeric if the label
        # doesn't ALSO have an essay shape ("describe your years of...").
        if not any(p in label_norm for p in _LONG_ANSWER_PATTERNS):
            return NUMERIC
    if any(label_norm.startswith(p) for p in _YESNO_LABEL_PATTERNS):
        return YESNO
    if any(p in label_norm for p in _LONG_ANSWER_PATTERNS):
        if len(label) >= 25:
            return TEXT_LONG
    # ── 3. Length hint — input maxlength signals short vs long ──
    if max_length and max_length >= 500:
        return TEXT_LONG
    # ── 4. Default ──
    return TEXT_SHORT


def constraint_clause(shape: str, options: list[str] | None = None) -> str:
    """Return a sentence describing the answer constraint for inclusion in
    an LLM prompt. Empty string for unknown shapes."""
    if shape == YESNO:
        return ("Your answer MUST be exactly one of: 'Yes' or 'No'. "
                "No other text.")
    if shape == NUMERIC:
        return ("Your answer MUST be digits only (optionally with one "
                "leading +/-). No words, no units, no punctuation. "
                "Examples: '6', '12', '0', '50000'.")
    if shape == DATE:
        return ("Your answer MUST be a date in MM/DD/YYYY format. "
                "Examples: '06/15/2001', '05/01/2027'. No other text.")
    if shape == CHOICE and options:
        opts_str = ", ".join(f"'{o}'" for o in options[:30])
        return (f"Your answer MUST be exactly one of: {opts_str}. "
                f"No other text.")
    if shape == TEXT_SHORT:
        return ("Your answer MUST be a single line of plain text, "
                "≤80 characters, no quotes.")
    if shape == TEXT_LONG:
        return ("Your answer MUST be plain text, 80-400 words, well-written "
                "but concise. No markdown, no bullet points.")
    return ""


def validate(answer: str, shape: str,
              options: list[str] | None = None) -> tuple[bool, str]:
    """Return (is_valid, reason). When invalid the caller can either
    retry the LLM call with the reason as feedback, or fall back."""
    if not answer:
        return (False, "empty answer")
    a = answer.strip()
    if shape == YESNO:
        if a.lower() in ("yes", "no", "y", "n"):
            return (True, "")
        return (False, f"answer {a!r} is not 'Yes' or 'No'")
    if shape == NUMERIC:
        if re.match(r"^[+-]?\d+(\.\d+)?$", a):
            return (True, "")
        return (False, f"answer {a!r} is not a plain number")
    if shape == DATE:
        if re.match(r"^\d{1,2}/\d{1,2}/\d{4}$", a):
            return (True, "")
        # Tolerate YYYY-MM-DD and rewrite later.
        if re.match(r"^\d{4}-\d{1,2}-\d{1,2}$", a):
            return (True, "")
        return (False, f"answer {a!r} is not MM/DD/YYYY")
    if shape == CHOICE and options:
        a_low = a.lower().strip()
        for o in options:
            if a_low == o.lower().strip():
                return (True, "")
        return (False, f"answer {a!r} is not one of the allowed options")
    if shape == TEXT_SHORT:
        if len(a) > 200:
            return (False, f"answer too long ({len(a)} chars; need ≤200)")
        return (True, "")
    if shape == TEXT_LONG:
        if len(a) > 4000:
            return (False, f"answer too long ({len(a)} chars; need ≤4000)")
        return (True, "")
    return (True, "")


def normalize(answer: str, shape: str) -> str:
    """Post-process a valid answer into the canonical form (Y/n → Yes;
    YYYY-MM-DD → MM/DD/YYYY)."""
    a = (answer or "").strip()
    if shape == YESNO:
        return "Yes" if a.lower().startswith("y") else "No"
    if shape == NUMERIC:
        m = re.match(r"^([+-]?\d+(?:\.\d+)?)", a)
        if m:
            return m.group(1)
    if shape == DATE:
        m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", a)
        if m:
            return f"{int(m.group(2)):02d}/{int(m.group(3)):02d}/{m.group(1)}"
    return a


if __name__ == "__main__":
    cases = [
        ("Are you authorized to work in the US?", "radio", "", ["Yes", "No"]),
        ("How many years of Python?", "input", "number", []),
        ("What is your date of birth?", "input", "date", []),
        ("Why are you interested in this role?", "textarea", "", []),
        ("Salary expectations", "input", "text", []),
        ("Highest level of education", "select", "", ["Bachelor's", "Master's", "PhD"]),
        ("Comments", "textarea", "", []),
    ]
    for label, kind, itype, opts in cases:
        s = classify(label=label, kind=kind, input_type=itype, options=opts)
        c = constraint_clause(s, opts)
        print(f"  {label!r:50s} -> {s}")
        print(f"    constraint: {c[:80]}...")

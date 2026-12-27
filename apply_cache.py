#!/usr/bin/env python3
"""
Per-ATS action cache — Stagehand-style deterministic replay.

After the SOM loop successfully submits an application on (say)
boards.greenhouse.io, we record the mapping that worked:

    fingerprint(form layout) → { label_norm → profile_key }

On the NEXT application against the same ATS host + form fingerprint, we
LOOK UP the mapping and pre-fill ALL fields deterministically BEFORE
Gemini sees the page. Gemini still drives the actual Submit click and any
fields not in the cache (essays, novel screening questions, etc).

Why this matters:
  - 3rd+ Greenhouse / Lever / Workday application of the night runs near-
    deterministically — no Gemini round-trip per field, much less chance
    of mis-classification, near-zero risk of rate-limit.
  - The cache is purely additive: a fingerprint mismatch falls back to
    the existing Gemini-driven loop with no penalty.
  - 100% local + 100% free: cache is a JSON file at
    others/apply_cache.json, no API calls.

Schema:
  {
    "boards.greenhouse.io": {
       "<form_sha256>": {
          "field_map": {"first name": "profile.first_name", ...},
          "submit_label": "submit application",
          "success_count": 4,
          "last_success_ts": "2026-06-07T03:14:00Z",
          "field_sample": ["first name", "last name", "email", ...]
       },
       ...
    },
    ...
  }
"""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_BASE_DIR = Path(__file__).resolve().parent
_CACHE_PATH = _BASE_DIR / "others" / "apply_cache.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ats_host(url: str) -> str:
    """Strip path / params to the registrable host part. We key on the
    bare host so different roles on the same Greenhouse board hit the
    same cache bucket."""
    if not url:
        return ""
    try:
        from urllib.parse import urlparse
        h = (urlparse(url).hostname or "").lower()
        # Collapse subdomains so jobs.lever.co and boards.greenhouse.io
        # share their cache buckets across companies.
        for known in ("greenhouse.io", "lever.co", "ashbyhq.com",
                      "myworkdayjobs.com", "workable.com",
                      "smartrecruiters.com", "icims.com",
                      "jobvite.com", "bamboohr.com", "wellfound.com",
                      "rippling.com"):
            if h.endswith(known):
                return known
        return h
    except Exception:
        return ""


def _norm_label(s: str) -> str:
    """Normalise label for fingerprint + key — case-folded, whitespace-
    collapsed, punctuation-stripped, asterisks (required indicators) dropped."""
    if not s:
        return ""
    s = s.lower().replace("*", " ").replace("(required)", " ")
    s = " ".join(s.split())
    # Drop trailing colon / question mark that some ATSes append.
    s = s.rstrip(":?.,")
    return s[:80]


def fingerprint_form(page_field_index: list[dict]) -> str:
    """SHA-256 of a sorted list of (kind, normalised-label) tuples. Stable
    across re-orderings and per-applicant data — two applications against
    the same Greenhouse form template produce the same fingerprint."""
    if not page_field_index:
        return ""
    rows: list[str] = []
    for fi in page_field_index:
        lbl = _norm_label(fi.get("label") or "")
        kind = (fi.get("kind") or "").strip().lower()
        if not lbl or not kind:
            continue
        rows.append(f"{kind}::{lbl}")
    rows.sort()
    if not rows:
        return ""
    return hashlib.sha256("|".join(rows).encode("utf-8")).hexdigest()[:24]


def _load() -> dict:
    if not _CACHE_PATH.exists():
        return {}
    try:
        with open(_CACHE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _atomic_write(data: dict) -> None:
    _CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = _CACHE_PATH.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, _CACHE_PATH)


def lookup_mapping(url: str, page_field_index: list[dict]) -> dict | None:
    """Returns the cached label→profile_key map for this (host, fingerprint)
    if one exists with success_count ≥ 1. Otherwise None.

    Use this in the SOM prefill stage BEFORE asking Gemini."""
    host = _ats_host(url)
    fp = fingerprint_form(page_field_index)
    if not host or not fp:
        return None
    data = _load()
    bucket = data.get(host, {})
    entry = bucket.get(fp)
    if not entry:
        return None
    fm = entry.get("field_map") or {}
    if not isinstance(fm, dict) or not fm:
        return None
    return {
        "field_map": dict(fm),
        "submit_label": entry.get("submit_label", ""),
        "success_count": int(entry.get("success_count", 0)),
        "host": host,
        "fingerprint": fp,
    }


def record_success(url: str, page_field_index: list[dict],
                    label_to_profile_key: dict[str, str],
                    submit_label: str = "") -> None:
    """Persist the mapping that worked. Called by the SOM loop after a
    confirmed DONE. Bumps success_count if the entry already existed."""
    host = _ats_host(url)
    fp = fingerprint_form(page_field_index)
    if not host or not fp or not label_to_profile_key:
        return
    # Normalise the keys so lookups always match.
    fm_norm: dict[str, str] = {}
    for k, v in label_to_profile_key.items():
        nk = _norm_label(k)
        if nk and v:
            fm_norm[nk] = str(v)
    if not fm_norm:
        return
    data = _load()
    bucket = data.setdefault(host, {})
    prev = bucket.get(fp, {})
    success_count = int(prev.get("success_count", 0)) + 1
    # Merge — newly observed mappings extend the cache; old ones survive.
    merged = dict(prev.get("field_map", {}) or {})
    merged.update(fm_norm)
    sample = []
    try:
        for fi in (page_field_index or [])[:20]:
            lbl = _norm_label(fi.get("label") or "")
            if lbl:
                sample.append(lbl)
    except Exception:
        sample = []
    bucket[fp] = {
        "field_map": merged,
        "submit_label": submit_label or prev.get("submit_label", ""),
        "success_count": success_count,
        "last_success_ts": _now_iso(),
        "field_sample": sample[:20],
    }
    _atomic_write(data)


def stats() -> dict:
    data = _load()
    out = {"hosts": 0, "fingerprints": 0, "total_success": 0}
    for host, bucket in data.items():
        out["hosts"] += 1
        for fp, entry in (bucket or {}).items():
            out["fingerprints"] += 1
            out["total_success"] += int(entry.get("success_count", 0))
    return out


if __name__ == "__main__":
    print(f"Cache path: {_CACHE_PATH}")
    s = stats()
    print(f"Hosts: {s['hosts']}, Fingerprints: {s['fingerprints']}, "
          f"Successes: {s['total_success']}")

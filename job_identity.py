"""Posting identity shared by duplicate checks and generated document names."""

import hashlib
import json
import re
import unicodedata
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

UUID = re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.I)
TRACKING = {"source", "ref", "refid", "trackingid", "gh_src", "lever-source", "lever-via", "trk"}
ID_QUERY = {"jobid", "job_id", "currentjobid", "gh_jid", "postingid", "posting_id", "jid", "id"}
REQ_QUERY = {"req", "reqid", "req_id", "requisitionid", "requisition_id"}


def kit_blocking_postings(state_dir: Path):
    """Read optional Muse history and review queues without changing their state."""
    blocking = {"applied", "done", "submitted", "confirmed", "successful",
                "parked", "ready_for_review", "submission_unconfirmed",
                "screened_out", "shelved", "manual_review", "pending"}
    queue_names = {"parked", "screened_out", "manual_shelf", "shelf",
                   "unconfirmed", "submission_unconfirmed"}
    for filename in ("applied_history.json", "manual_shelf.json"):
        try:
            data = json.loads((state_dir / filename).read_text(encoding="utf-8-sig"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            continue
        groups = data.items() if isinstance(data, dict) else (("", data),)
        for group, rows in groups:
            if not isinstance(rows, list):
                continue
            queue = group in queue_names or filename == "manual_shelf.json"
            for row in rows:
                if not isinstance(row, dict):
                    continue
                status = re.sub(r"[\s-]+", "_", normalized(row.get("status")))
                if status not in blocking and (status or not (queue or group == "submitted")):
                    continue
                yield {
                    **row,
                    "url": row.get("url") or row.get("link") or "",
                    "title": row.get("title") or row.get("role") or "",
                }


def normalized(value):
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).casefold().split())


def metadata(text):
    result = {}
    patterns = {
        "company": r"^COMPANY\s*:\s*(.+)$",
        "title": r"^ROLE\s*:\s*(.+)$",
        "url": r"^(?:JOB_URL|POSTING_URL)\s*:\s*(https?://\S+)",
        "job_id": r"^\s*(?:JOB[_ ]ID|POSTING[_ ]ID)\s*:\s*([\w.-]+)",
        "req": r"^\s*(?:REQ[_ ]ID|REQUISITION(?:[_ ]ID)?|JOB REQUISITION ID)\s*:\s*([\w.-]+)",
    }
    for key, pattern in patterns.items():
        match = re.search(pattern, text or "", re.I | re.M)
        if match:
            result[key] = match.group(1).strip()
    return result


def posting_identity(url="", job_id="", req="", req_id=""):
    ids = {normalized(job_id)} - {""}
    reqs = {normalized(req), normalized(req_id)} - {""}
    canonical, scope = "", ""
    try:
        parsed = urlsplit(str(url or "").strip())
        host = (parsed.hostname or "").casefold()
        path = unquote(parsed.path).rstrip("/")
        query = [(k, v) for k, v in parse_qsl(parsed.query) if k.casefold() not in TRACKING and not k.casefold().startswith("utm_")]
        if host in {"boards.greenhouse.io", "job-boards.greenhouse.io",
                    "boards.eu.greenhouse.io", "job-boards.eu.greenhouse.io"} and path == "/embed/job_app":
            boards = [v for k, v in query if k == "for"]
            tokens = [v for k, v in query if k == "token"]
            if (len(boards) == len(tokens) == 1 and re.fullmatch(r"[\w-]+", boards[0], re.ASCII)
                    and re.fullmatch(r"\d+", tokens[0], re.ASCII)):
                path = f"/{boards[0].lower()}/jobs/{tokens[0]}"
                query = []
        for key, value in query:
            if key.casefold() in ID_QUERY:
                ids.add(normalized(value))
            elif key.casefold() in REQ_QUERY:
                reqs.add(normalized(value))
        if host:
            scope = host
            path = re.sub(r"/(?:application|apply|confirmation|thank-you)$", "", path, flags=re.I)
            if host in {"boards.greenhouse.io", "job-boards.greenhouse.io"}:
                host = scope = "greenhouse.io"
            elif host in {"boards.eu.greenhouse.io", "job-boards.eu.greenhouse.io"}:
                host = scope = "eu.greenhouse.io"
            elif host.endswith(".myworkdayjobs.com"):
                scope = "workday:" + host.split(".")[0]
            tail = path.rsplit("/", 1)[-1]
            uuids = UUID.findall(path)
            if uuids:
                ids.update(value.casefold() for value in uuids)
            elif re.fullmatch(r"\d{3,}", tail):
                ids.add(tail)
            else:
                requisition = re.search(r"(?:^|_)((?:jr|req|r)[-_]?\d{3,}(?:-\d+)?)$", tail, re.I)
                if requisition:
                    reqs.add(requisition.group(1).casefold())
                elif (trailing := re.search(r"[-_](\d{5,})$", tail)):
                    ids.add(trailing.group(1))
            if ids or reqs or (tail and tail.casefold() not in {"job", "jobs", "careers", "career", "index.html"}):
                canonical = urlunsplit(("https", host, path, urlencode(sorted(query)), ""))
    except (TypeError, ValueError):
        pass
    return {"url": canonical, "scope": scope, "ids": ids, "reqs": reqs}


def row_identity(row):
    return posting_identity(row.get("url", ""), row.get("job_id", ""), row.get("req", ""), row.get("req_id", ""))


def _id_aliases(values):
    aliases = set(values)
    for value in values:
        if re.fullmatch(r"(?:jr|req|r)[-_]?\d+(?:-\d+)?", value, re.I):
            aliases.add(re.sub(r"\D", "", value))
    return aliases


def posting_match_reason(candidate, previous):
    current, saved = row_identity(candidate), row_identity(previous)
    company, title = normalized(candidate.get("company")), normalized(candidate.get("title"))
    old_company, old_title = normalized(previous.get("company")), normalized(previous.get("title"))
    same_pair = bool(company and title and company == old_company and title == old_title)
    compatible = not current["scope"] or not saved["scope"] or current["scope"] == saved["scope"]
    company_compatible = not company or not old_company or company == old_company
    if compatible and (current["scope"] == saved["scope"] or company_compatible):
        match = _id_aliases(current["ids"] | current["reqs"]) & _id_aliases(saved["ids"] | saved["reqs"])
        if match:
            return "same job/requisition ID " + sorted(match)[0]
        if current["ids"] and saved["ids"]:
            return ""
        if current["reqs"] and saved["reqs"]:
            return ""
    if current["url"] and current["url"] == saved["url"]:
        return "same posting URL"
    if same_pair:
        return "same company and position; no comparable job ID available"
    return ""


def document_filename_base(company, role, job_text, *, url="", job_id="", req=""):
    saved = metadata(job_text)
    company, role = saved.get("company") or company, saved.get("title") or role
    identity = posting_identity(url or saved.get("url", ""), job_id or saved.get("job_id", ""), req or saved.get("req", ""))
    ids = identity["ids"] or identity["reqs"]
    if ids:
        token = "JOB_" + sorted(ids)[0]
    else:
        value = identity["url"] or " ".join((job_text or "").split()) or f"{company}|{role}"
        token = ("POST_" if identity["url"] else "JD_") + hashlib.sha256(value.encode()).hexdigest()[:12]

    def safe(value, limit):
        clean = re.sub(r"[^\w.-]+", "_", str(value or "").strip()).strip("_.") or "Unknown"
        if len(clean) > limit:
            clean = clean[:limit - 9] + "_" + hashlib.sha256(clean.encode()).hexdigest()[:8]
        return clean

    return "_".join((safe(company, 36), safe(role, 64), safe(token, 48)))

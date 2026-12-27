"""Check explicit graduation windows against saved applicant dates."""

import html
import json
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit, parse_qsl, urlencode, urljoin


MONTHS = [
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
]
MONTH_PATTERN = "(?:" + "|".join(m + "|" + m[:3] for m in MONTHS) + r")\.?"
DATE_PATTERN = r"(" + MONTH_PATTERN + r")\s+((?:19|20)\d{2})"


def graduation_window_issue(text, profile):
    month, year = profile.get("graduation_month"), profile.get("graduation_year")
    if not month or not year:
        return ""
    applicant = int(year) * 12 + int(month)
    pattern = DATE_PATTERN + r"\s*(?:[-–—]|to|through|and)\s*" + DATE_PATTERN
    year_end_pattern = DATE_PATTERN + r"\s*(?:[-–—]|to|through|and)\s*((?:19|20)\d{2})\b"
    for sentence in re.split(r"\n+|(?<=[.!?])\s+", str(text)):
        if not re.search(r"\bgraduat(?:ing|ion|e|es)\b", sentence, re.I):
            continue
        if re.search(
            r"prefer(?:red|ably)?|ideally|recommended", sentence, re.I
        ) and not re.search(r"must|required|only", sentence, re.I):
            continue
        for match in re.finditer(pattern, sentence, re.I):
            m1, y1, m2, y2 = match.groups()
            left = int(y1) * 12 + next(
                i + 1
                for i, m in enumerate(MONTHS)
                if m.startswith(m1.lower().rstrip("."))
            )
            right = int(y2) * 12 + next(
                i + 1
                for i, m in enumerate(MONTHS)
                if m.startswith(m2.lower().rstrip("."))
            )
            if left <= right and not left <= applicant <= right:
                return (
                    "Saved graduation "
                    + MONTHS[int(month) - 1].capitalize()
                    + " "
                    + str(year)
                    + " is outside the required graduation window "
                    + match.group(0)
                    + ". Source: "
                    + sentence.strip()
                )
        for match in re.finditer(year_end_pattern, sentence, re.I):
            start_month, start_year, end_year = match.groups()
            left = int(start_year) * 12 + next(i + 1 for i, m in enumerate(MONTHS)
                                              if m.startswith(start_month.lower().rstrip('.')))
            right = int(end_year) * 12 + 12
            if left <= right and not left <= applicant <= right:
                return (f"Saved graduation {MONTHS[int(month)-1].capitalize()} {year} is outside "
                        f"the required graduation window {match.group(0)}. Source: {sentence.strip()}")
    return ""


def _posting_url_key(url):
    try:
        parsed = urlsplit(str(url))
    except ValueError:
        return None
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username or parsed.password:
        return None
    query = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True)
             if not k.lower().startswith('utm_') and k.lower() not in ('lang', 'locale', 'source', 'gh_src')]
    return parsed.netloc.lower(), parsed.path.rstrip('/'), urlencode(sorted(query))


class _JobSchemaParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.collecting = False
        self.parts = []
        self.scripts = []

    def handle_starttag(self, tag, attrs):
        if tag.lower() == 'script':
            self.collecting = str(dict(attrs).get('type') or '').lower().split(';')[0].strip() == 'application/ld+json'
            self.parts = []

    def handle_data(self, data):
        if self.collecting:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == 'script' and self.collecting:
            self.scripts.append(''.join(self.parts))
            self.collecting = False


def structured_posting_description(markup, requested_url, final_url=None):
    """Read public JobPosting data only for this posting, never a board redirect."""
    key = _posting_url_key(requested_url)
    if key is None or _posting_url_key(final_url or requested_url) != key:
        return ''
    parser = _JobSchemaParser()
    parser.feed(str(markup))
    postings = []
    def visit(value):
        if isinstance(value, list):
            for item in value:
                visit(item)
        elif isinstance(value, dict):
            kind = value.get('@type', [])
            if 'JobPosting' in (kind if isinstance(kind, list) else [kind]):
                postings.append(value)
            for item in value.values():
                if isinstance(item, (dict, list)):
                    visit(item)
    for script in parser.scripts:
        try:
            visit(json.loads(script))
        except (ValueError, TypeError, RecursionError):
            continue
    descriptions = set()
    for posting in postings:
        url = posting.get('url')
        if not isinstance(url, str) or _posting_url_key(urljoin(requested_url, url)) != key:
            continue
        raw = posting.get('description')
        if not isinstance(raw, str) or not raw.strip():
            continue
        raw = re.sub(r'<(?:script|style)\b[^>]*>.*?</(?:script|style)>', '', raw, flags=re.I | re.S)
        raw = re.sub(r'</?(?:p|div|li|br|h[1-6])\b[^>]*>', '\n', raw, flags=re.I)
        raw = re.sub(r'<[^>]+>', ' ', raw)
        plain = re.sub(r'[ \t\r\f\v\xa0]+', ' ', html.unescape(raw))
        plain = re.sub(r'\n\s*\n+', '\n\n', plain).strip()
        if plain:
            descriptions.add(plain)
    return next(iter(descriptions)) if len(descriptions) == 1 else ''


def workday_cxs_url(url):
    """Public Workday job JSON endpoint for a posting URL, or "".

    Workday renders postings client-side, so the JD is absent from the served
    HTML and the DOM extractor sees metadata only (Nissan 2026-11-10). The CXS
    endpoint returns the same jobDescription the page hydrates from.
    """
    parsed = urlsplit(url)
    hostname = (parsed.hostname or "").lower()
    if not hostname.endswith(".myworkdayjobs.com"):
        return ""
    parts = [p for p in parsed.path.strip("/").split("/") if p]
    if len(parts) < 4 or parts[2] != "job":
        return ""
    job_path = "/".join(parts[3:])
    if job_path.endswith("/apply"):
        job_path = job_path[:-6]
    if not job_path:
        return ""
    tenant = hostname.split(".")[0]
    return f"https://{hostname}/wday/cxs/{tenant}/{parts[1]}/job/{job_path}"


def public_posting_description(url, get=None):
    if get is None:
        import requests

        get = requests.get
    parsed = urlsplit(url)
    parts = parsed.path.strip("/").split("/")
    endpoint = ""
    kind = ""
    if parsed.hostname == "jobs.ashbyhq.com" and len(parts) >= 2:
        endpoint = "https://api.ashbyhq.com/posting-api/job-board/" + parts[0]
        kind = "ashby"
    elif (
        parsed.hostname in ("job-boards.greenhouse.io", "boards.greenhouse.io")
        and len(parts) >= 3
        and parts[1] == "jobs"
    ):
        endpoint = (
            "https://boards-api.greenhouse.io/v1/boards/"
            + parts[0]
            + "/jobs/"
            + parts[2]
        )
        kind = "greenhouse"
    elif workday_cxs_url(url):
        endpoint = workday_cxs_url(url)
        kind = "workday"
    try:
        if not endpoint:
            response = get(url, timeout=(5, 12))
            response.raise_for_status()
            return structured_posting_description(response.text, url, response.url)
        response = get(endpoint, timeout=(5, 12))
        response.raise_for_status()
        data = response.json()
        if kind == "ashby":
            matches = [
                row
                for row in data.get("jobs", [])
                if any(
                    parts[1] in str(row.get(key, ""))
                    for key in ("id", "jobUrl", "applyUrl")
                )
            ]
            if len(matches) != 1:
                return ""
            data = matches[0]
        countries = []
        if kind == 'ashby':
            for place in [data] + list(data.get('secondaryLocations') or []):
                country = ((place.get('address') or {}).get('postalAddress') or {}).get('addressCountry')
                if isinstance(country, str) and country.strip() and country not in countries:
                    countries.append(country.strip())
        if kind == "workday":
            raw = (data.get("jobPostingInfo") or {}).get("jobDescription") or ""
        else:
            raw = (
                data.get("descriptionPlain")
                or data.get("content")
                or data.get("descriptionHtml")
                or ""
            )
        description = re.sub(r"<[^>]+>", "\n", html.unescape(raw)).strip()
        if description and countries:
            description = 'EMPLOYER_POSTING_COUNTRIES: ' + json.dumps(countries) + '\n' + description
        return description
    except Exception:
        return ""

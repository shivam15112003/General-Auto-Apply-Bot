"""Bounded navigation for external job pages."""

import re
from urllib.parse import parse_qsl, urlsplit, urlunsplit

from selenium.common.exceptions import TimeoutException


def _page_key(url):
    parts = urlsplit(url)
    return parts.scheme, parts.netloc, parts.path.rstrip("/"), sorted(parse_qsl(parts.query))


def load_job_page(driver, url, *, timeout=30, log=print):
    """Keep a usable requested page when an unfinished resource times out."""
    driver.set_page_load_timeout(timeout)
    try:
        driver.get(url)
    except TimeoutException:
        if _page_key(driver.current_url) != _page_key(url):
            raise
        driver.execute_script("window.stop()")
        usable = driver.execute_script("""
            return (document.readyState === 'interactive' || document.readyState === 'complete') &&
                !!document.body && (document.body.innerText.trim().length > 250 ||
                !!document.querySelector('form input:not([type="hidden"]), form textarea, form select'));
        """)
        if usable is not True:
            raise
        log("[navigation] Page load timed out; continuing from the requested posting's rendered content.")


def known_application_url(url):
    """Return only documented ATS routes that keep the same posting ID."""
    parts = urlsplit(url)
    suffix = {"jobs.ashbyhq.com": "/application", "jobs.lever.co": "/apply"}.get(parts.hostname)
    path = parts.path.rstrip("/")
    if not suffix or parts.scheme != "https" or parts.netloc != parts.hostname:
        return None
    if not re.fullmatch(r"/[a-zA-Z0-9._-]+/[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", path):
        return None
    return urlunsplit(parts._replace(path=path + suffix, fragment=""))

"""Where a new account came from: Meta (Facebook / Instagram) ads or not.

The site remembers the first ad visit in the ``pf_src`` cookie (set by the
web app from ``utm_source`` / ``fbclid`` on the landing URL, see
frontend/components/AdSourceCapture.tsx). At sign-up the server reads it,
stores the source on the account, and only Meta ad sign-ups get the free
generations from Admin > Settings > Free generations.
"""

from __future__ import annotations

from urllib.parse import parse_qsl, unquote

from fastapi import Request

COOKIE = "pf_src"
META = "meta"

# utm_source values Meta ad links use (Meta's own {{site_source_name}} gives fb, ig, msg, an).
META_SOURCES = frozenset(
    {"facebook", "fb", "ig", "instagram", "meta", "msg", "messenger", "an", "audience_network", "facebook_ads", "fb_ads", "meta_ads"}
)
_UTM_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_content", "utm_term")


def parse(raw: str | None) -> tuple[str, str]:
    """(source, utm summary) from the cookie value; ("", "") when nothing useful."""

    if not raw:
        return "", ""
    if "=" not in raw:  # the whole value was URL-encoded once more
        raw = unquote(raw)
    try:
        pairs = dict(parse_qsl(raw[:1000], keep_blank_values=False))
    except ValueError:
        return "", ""
    utm = {k: pairs[k].strip()[:80] for k in _UTM_KEYS if pairs.get(k, "").strip()}
    clicked = bool(pairs.get("fbclid"))
    source = META if clicked or utm.get("utm_source", "").lower() in META_SOURCES else ""
    parts = [f"{k.removeprefix('utm_')}={v}" for k, v in utm.items()]
    if clicked:
        parts.append("fbclid")
    return source, " ".join(parts)[:300]


def from_request(request: Request | None) -> tuple[str, str]:
    """The sign-up source for this request: our cookie, else Meta's own click cookie (_fbc)."""

    if request is None:
        return "", ""
    source, utm = parse(request.cookies.get(COOKIE))
    if not source and request.cookies.get("_fbc"):
        source, utm = META, (utm + " fbc").strip()
    return source, utm


def label(source: str) -> str:
    return "Meta ads" if source == META else ""

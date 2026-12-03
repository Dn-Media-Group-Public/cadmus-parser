"""One rule for "the upstream model is busy" (docs/implemented-plans/thin-sidecars.md): an upstream 429 or 503 becomes `503 {"error": "upstream busy"}`, with
`Retry-After` copied when it is a number of seconds. Everything else stays an error (502). A busy call consumed no model capacity: the callers record no usage row."""

import logging

from starlette.responses import JSONResponse

log = logging.getLogger("sidecar")


def busy_response(r, feature: str = "", profile: str = "") -> JSONResponse | None:
    """The 503 to answer for an upstream response `r` (anything with `status_code` and `headers`), or None when it is not a busy answer."""
    if r.status_code not in (429, 503):
        return None
    ra = (r.headers.get("retry-after") or "").strip()
    log.warning("%s profile %s: upstream %s, retry-after %s", feature, profile, r.status_code, ra or "-")
    return JSONResponse({"error": "upstream busy"}, 503, {"Retry-After": ra} if ra.isdigit() else None)

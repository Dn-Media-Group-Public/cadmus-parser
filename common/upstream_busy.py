"""One rule for "the upstream model is busy" (docs/implemented-plans/thin-sidecars.md): an upstream 429 or 503, or the 500 of a scale-to-zero platform that rejects
overflow with it (docs/implemented-plans/upstream-overflow-retry.md), becomes `503 {"error": "upstream busy"}`, with `Retry-After` copied when it is a number of seconds.
Everything else stays an error (502). A busy call consumed no model capacity: the callers record no usage row."""

import logging

from starlette.responses import JSONResponse

log = logging.getLogger("sidecar")
# ponytail: the text of Google's generic error page, as it arrives inside LiteLLM's 500. If the wording changes, the 500 is a plain failure again.
OVERFLOW = "Please try again in 30 seconds"


def busy_response(r, feature: str = "", profile: str = "") -> JSONResponse | None:
    """The 503 to answer for an upstream response `r`, or None when it is not a busy answer. `r` is anything with `status_code`: an httpx response that has been
    read, or a client library's error without `headers` and `text` (its message then holds the body)."""
    status = getattr(r, "status_code", None)
    overflow = status == 500 and OVERFLOW in (getattr(r, "text", None) or str(r))
    if status not in (429, 503) and not overflow:
        return None
    ra = ((getattr(r, "headers", None) or {}).get("retry-after") or "").strip()
    ra = ra if ra.isdigit() else "30" if overflow else ""
    log.warning("%s profile %s: upstream %s, retry-after %s", feature, profile, status, ra or "-")
    return JSONResponse({"error": "upstream busy"}, 503, {"Retry-After": ra} if ra else None)

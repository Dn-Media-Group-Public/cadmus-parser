"""Layout chain client (docs/implemented-plans/figure-extraction.md): the regions on a page image from the profiles the job named, in order, through the layout sidecar's protocol.
The wrapper puts CADMUS_LAYOUT_CHAIN (the `layout` feature: pages that go the text route) and CADMUS_LAYOUT_IMAGE_CHAIN (`layout-image`: pages that go the image route, docs/implemented-plans/ocr-models.md)
= JSON [{name, url, token}, ...] in the environment, exactly the profiles the job asked for; without one there is no code path for that route.
A page goes to the next profile when a profile's answer is unreliable (no box of any label, or a confidence below the profile's own `escalate_below`, which the sidecar reports
with the answer) and on any error; 503 (busy) is waited out, not counted (sidecar_call). The last profile's answer stands."""

import json
import os

from cadmus_parser_server import sidecar_call

TIMEOUT = int(os.environ.get("CADMUS_LAYOUT_TIMEOUT") or 120)


def chain(kind: str = "layout") -> list:
    """The chain of `kind`: "layout" (text route) or "layout-image" (image route)."""
    return json.loads(os.environ.get("CADMUS_LAYOUT_CHAIN" if kind == "layout" else "CADMUS_LAYOUT_IMAGE_CHAIN") or "[]")


def enabled(kind: str = "layout") -> bool:
    return bool(chain(kind))


def call(entry: dict, png: bytes) -> dict:
    """One POST /process of the profile `entry`. Raises on any failure; waits while it answers 503."""
    headers = {"Authorization": f"Bearer {entry['token']}", "Content-Type": "image/png"}
    return json.loads(sidecar_call.post(entry["url"].rstrip("/") + "/process", png, headers, TIMEOUT, "layout"))


def confidence(ans: dict) -> float | None:
    """The engine's page-level score, else the mean score of its boxes, else None (no boxes)."""
    if ans.get("score") is not None:
        return float(ans["score"])
    s = [float(b["score"]) for b in ans["boxes"] if b.get("score") is not None]
    return sum(s) / len(s) if s else None


def reliable(ans: dict) -> bool:
    if not ans["boxes"]:
        return False  # a page without pictures is normal, but a page without any region at all is a detector that saw nothing
    below, c = ans.get("escalate_below"), confidence(ans)
    return below is None or c is None or c >= float(below)


def detect(png: bytes, kind: str = "layout", call_fn=None) -> tuple[dict | None, str, list]:
    """(answer, profile name, notes) of the first reliable answer, else of the last profile's answer; (None, "", notes) when nothing answered."""
    call_fn, notes, tried = call_fn or call, [], []
    ch = chain(kind)
    for i, entry in enumerate(ch):
        try:
            ans = call_fn(entry, png)
            ans["boxes"]  # noqa: B018  a malformed answer is a failed attempt
        except Exception as e:  # noqa: BLE001  down, token, 502 (unparseable upstream), bad JSON
            tried.append(entry["name"])
            notes.append(f"layout {entry['name']} failed ({type(e).__name__})")
            continue
        if reliable(ans) or i == len(ch) - 1:
            return ans, entry["name"], [*notes, f"layout {entry['name']}" + (f" (escalated from {', '.join(tried)})" if tried else "")]
        tried.append(entry["name"])
        notes.append(f"layout {entry['name']} unsure")
    return None, "", notes

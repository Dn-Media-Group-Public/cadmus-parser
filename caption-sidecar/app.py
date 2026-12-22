"""The caption sidecar: one image, or up to 20 keyframes, in; the raw text of ONE upstream vision call out (docs/sidecar-protocol.md). No retry, validation or
fallback: those are processors (server/cadmus_parser_server/caption.py). POST /process with `Authorization: Bearer <token>`:
- an image: the body is the image (`Content-Type: image/*`);
- a video window: `Content-Type: multipart/mixed`, one `image/*` part per keyframe in order, and `X-Frame-Times: 0.0,3.4,...` (seconds, one per part).
Answer: JSON `{"text", "finish_reason", "block_reason", "model"}`. Errors are JSON `{"error": ...}` (400, 401, 413, 415, 502, 503: the upstream is busy, retry later).
CADMUS_CAPTION_PROFILES: {name: {token, base_url, model, auth: none|bearer|google|oauth2, api_key?, audience?, token_url?, client_id?, client_secret?, client_secret_env?, scope?, token_auth?, prompt?, max_output_tokens?}} (JSON; chat completions with
`image_url` data URIs). CADMUS_CAPTION_ADMIN_TOKEN enables usage reporting."""

import base64
import email
import email.policy
import hmac
import json
import os
import sys
import time

import httpx
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "common"))  # the image has the common/ modules beside this file
import stream_body  # noqa: E402
import upstream_auth  # noqa: E402
from stream_body import TooLarge  # noqa: E402
from upstream_busy import busy_response  # noqa: E402
from usage import Usage  # noqa: E402

MAX_FRAMES = 20
PROMPT = ("Describe what the image shows for someone who cannot see it: the scene, people, objects, any visible text and what is happening. "
          "Be factual and concise. Markdown emphasis is allowed; raw HTML is not.")
VIDEO_PROMPT = ("The images are keyframes of one video, in order, each preceded by its time. Describe what happens in this part of the video for someone who cannot see it: "
                "scenes, people, objects, visible text and changes between the frames. Be factual and concise. Markdown emphasis is allowed; raw HTML is not.")


def mmss(s: float) -> str:
    return f"{int(s) // 60:02d}:{int(s) % 60:02d}"


def _profile_for(profiles: dict, auth_header: str, usage: Usage | None):
    token = auth_header[7:] if auth_header.startswith("Bearer ") else ""
    found = None
    for name, p in profiles.items():  # no early exit: the time does not tell which profile matched
        if hmac.compare_digest(token.encode(), p["token"].encode()):
            found = (name, p, None)
    if found is None and usage and (r := usage.resolve(token)):
        found = (r[0], profiles[r[0]], r[1])
    return found


def split_frames(ctype_header: str, body: bytes) -> list:
    """[(content type, bytes)] of the image parts of a multipart body; ValueError if it is not one."""
    msg = email.message_from_bytes(b"Content-Type: " + ctype_header.encode() + b"\r\n\r\n" + body, policy=email.policy.HTTP)
    if not msg.is_multipart():
        raise ValueError("not multipart")
    return [(part.get_content_type(), part.get_payload(decode=True) or b"") for part in msg.iter_parts()]


async def call_upstream(c: httpx.AsyncClient, p: dict, frames: list, times: list | None, name: str = "") -> tuple[dict, dict] | JSONResponse:
    """frames: [(content type, bytes | (length, chunks))]; times: seconds per frame, None for a single image. A frame that is (length, chunks) is streamed, never held.
    (answer for the processor, upstream usage dict), or the 503 to answer when the upstream is busy."""
    content = [{"type": "text", "text": p.get("prompt") or (VIDEO_PROMPT if times else PROMPT)}]
    stream = None
    for i, (ct, data) in enumerate(frames):
        if times:
            content.append({"type": "text", "text": f"[{mmss(times[i])}]"})
        if isinstance(data, tuple):
            stream, data = data, stream_body.MARK
        else:
            data = base64.b64encode(data).decode()
        content.append({"type": "image_url", "image_url": {"url": f"data:{ct};base64,{data}"}})
    payload = {"model": p["model"], "messages": [{"role": "user", "content": content}], "temperature": 0, "max_tokens": int(p.get("max_output_tokens") or 2048)}
    url = p["base_url"].rstrip("/") + "/chat/completions"
    if stream:
        hdrs, body = stream_body.json_body(payload, *stream)
        r = await upstream_auth.post(c, p, url, headers=hdrs, content=body)
    else:
        r = await upstream_auth.post(c, p, url, json=payload)
    if (busy := busy_response(r, "caption", name)) is not None:
        return busy
    r.raise_for_status()
    d = r.json()
    ch = (d.get("choices") or [{}])[0]
    block = (d.get("prompt_feedback") or {}).get("block_reason") or None
    return {"text": (ch.get("message") or {}).get("content") or "", "finish_reason": ch.get("finish_reason"), "block_reason": block, "model": p["model"]}, d.get("usage") or {}


def _ms(t0: float) -> int:
    return round((time.monotonic() - t0) * 1000)


def make_app(profiles: dict, max_body: int = 32 << 20, timeout: float = 120, transport=None, admin_token: str | None = None,
             max_calls: int = 20000) -> Starlette:
    upstream_auth.validate(profiles)
    usage = Usage(admin_token, max_calls)

    async def process(request: Request):
        found = _profile_for(profiles, request.headers.get("authorization", ""), usage)
        if found is None:
            return JSONResponse({"error": "unauthorized"}, 401)
        name, p, job = found
        ctype_header = request.headers.get("content-type", "")
        ctype = ctype_header.split(";")[0].strip().lower()
        if not (ctype.startswith("image/") or ctype == "multipart/mixed"):
            return JSONResponse({"error": "image or multipart/mixed only"}, 415)
        times = None
        try:
            if ctype == "multipart/mixed":  # parsed as a whole (at most MAX_FRAMES parts): read, not streamed
                n, chunks = await stream_body.incoming(request, max_body)
                frames = split_frames(ctype_header, b"".join([c async for c in chunks]))
                times = [float(x) for x in request.headers.get("x-frame-times", "").split(",") if x.strip()]
                if not frames or len(frames) > MAX_FRAMES or len(times) != len(frames) or not all(ct.startswith("image/") for ct, _ in frames):
                    raise ValueError("bad frames")
            else:
                frames = [(ctype, await stream_body.incoming(request, max_body))]  # (length, chunks): streamed
        except TooLarge:
            return JSONResponse({"error": "body too large"}, 413)
        except ValueError:
            return JSONResponse({"error": "bad request"}, 400)
        call = {"feature": "caption", "profile": name, "model": p["model"]}
        t0 = time.monotonic()
        try:
            async with httpx.AsyncClient(timeout=timeout, transport=transport) as c:
                res = await call_upstream(c, p, frames, times, name)
        except TooLarge:
            return JSONResponse({"error": "body too large"}, 413)
        except upstream_auth.TokenError as e:  # never reached the model: no usage row
            return JSONResponse({"error": str(e)}, 502)
        except Exception as e:  # noqa: BLE001  the processor counts the attempt as failed
            usage.record(job, **call, duration_ms=_ms(t0), outcome="error", unit="tokens", input=0, output=0)
            return JSONResponse({"error": f"upstream failed ({type(e).__name__})"}, 502)
        if isinstance(res, JSONResponse):  # upstream busy: not a model call, no usage row
            return res
        answer, u = res
        outcome = "blocked" if answer["block_reason"] or str(answer["finish_reason"]).lower() in ("content_filter", "safety") else "ok"
        usage.record(job, **call, duration_ms=_ms(t0), outcome=outcome, unit="tokens", input=u.get("prompt_tokens", 0), output=u.get("completion_tokens", 0))
        return JSONResponse(answer)

    return Starlette(routes=[Route("/process", process, methods=["POST"]), Route("/health", lambda r: JSONResponse({"ok": True})), *usage.routes(profiles)])


def app_from_env() -> Starlette:
    e = os.environ
    return make_app(json.loads(e["CADMUS_CAPTION_PROFILES"]), int(e.get("CADMUS_CAPTION_MAX_BODY") or 32 << 20), float(e.get("CADMUS_CAPTION_TIMEOUT") or 120),
                    admin_token=e.get("CADMUS_CAPTION_ADMIN_TOKEN") or None, max_calls=int(e.get("CADMUS_PARSE_USAGE_MAX_CALLS") or 20000))

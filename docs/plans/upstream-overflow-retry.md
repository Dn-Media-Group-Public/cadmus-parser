# Plan: wait and retry when the upstream overflows with a 500

## Problem / Goal

A scale-to-zero model service behind a gateway can reject overflow with **HTTP 500**, not 429/503. Seen on 2026-12-22: LightOnOCR on Cloud Run
(`maxScale 1`, `containerConcurrency 2`) behind LiteLLM. Under load, LiteLLM answered 500 with Google's `<title>500 Server Error</title> … Please try again in 30 seconds`
page inside its error message. `common/upstream_busy.py` treats only 429/503 as busy, so the OCR sidecar answered 502, nothing retried, and the page was left without
text while the job still finished. From 10:10 to 10:17 UTC, 86 OCR calls got 502 and 23 got 200.

The layout sidecar has the same gap, and a wider one: it does not use `upstream_busy.py`, so every upstream failure, 429 and 503 included, becomes 502 and is never
retried, contrary to `docs/sidecar-protocol.md`. No layout overflow has been seen: the `layout-image` (granite) 502s of that day had no matching gateway failure, so
they are most likely unreadable model answers (inferred). Those are not covered by this plan.

Goal: this overflow is waited out and retried like any other busy answer, in the ocr, asr, caption and layout sidecars.

That the 500 is a capacity rejection is **an inference, not confirmed**. For it: the model's log showed at most 2 running requests (the concurrency cap), none waiting,
and about 4 % KV cache in use. Against it: the service's Cloud Run log for 10:10–10:17 has only 200s, with no 429/500 entry and no warning.

Evidence (LiteLLM container log, excerpt):

```
model group 'ocr-eu-lighton-ocr-3-4b' failed … LiteLLM Retried: 1 times, LiteLLM Max Retries: 1
litellm.InternalServerError: InternalServerError: OpenAIException - <html><head> … <title>500 Server Error</title> …
<h1>Error: Server Error</h1> <h2>The server encountered an error and could not complete your request.<p>Please try again in 30 seconds.</h2>
```

## Design

One change, in the one place that defines "busy" (`common/upstream_busy.py`): a 500 whose body contains `Please try again in 30 seconds` is busy. The sidecar answers
`503 {"error": "upstream busy"}` with `Retry-After: 30` (the upstream's own `Retry-After` wins if it is a number). Every other 500 stays a 502.

- `server/cadmus_parser_server/sidecar_call.py` already waits and retries on 503: **no change**, no protocol change.
- `busy_response` needs the body. All current callers (ocr, asr, caption) pass an httpx response that has been read, so `r.text` is available; check this in the tests.
- A matching call records no usage row, like other busy answers.
- `layout-sidecar/app.py`: ask `busy_response` before reporting a failed call, for all three remote engines. `docling-serve` and `openai-vlm` raise
  `httpx.HTTPStatusError`, which carries `.response`. `mineru` raises the library's `HttpResponseError` (`status_code`, `response_text`, no headers; seen in
  mineru-vl-utils 2.1.0), which `run_mineru` currently wraps in `BadUpstream`, so it has to be let through or read from the cause. `busy_response` must accept it.
  An unreadable answer stays 502, so the parser still escalates.
- The MinerU client also retries 429/502/503/504 itself before raising; that stays.

Why match the body and not every 500: waiting is unlimited unless `CADMUS_PARSER_MAX_RETRY_TIME` or `CADMUS_PARSER_MAX_RETRIES` is set, so a 500 that always happens
(say, one image that crashes the model) would hold the job until its deadline. If Google changes the wording, behaviour falls back to what it is today.
The matched text is Google's generic error page, not specific to capacity, so other platform failures can match too; see open question 2.

## Implementation order

1. Capture one real overflow response as received by the sidecar (status and body through LiteLLM). Only LiteLLM's log of it has been seen. Use it as the test fixture.
2. Add failing tests in `ocr-sidecar/tests/test_ocr_sidecar.py`: matching 500 → 503 with `Retry-After: 30` and no usage row; any other 500 → 502 (existing assertion).
3. Change `busy_response`.
   Then the layout sidecar, tests first in `layout-sidecar/tests/test_layout_sidecar.py`: 429, 503 and the matching 500 → 503 with no usage row, for a VLM profile and
   for MinerU; any other failure → 502.
4. Update the docs below; rebuild the ocr, asr, caption and layout sidecar images and redeploy the consumer.

Pages already left empty are not repaired: a consumer reuses a finished job's output, so those jobs need a forced re-parse. That is not part of this plan.

## Files to change

| File | Change |
|---|---|
| `common/upstream_busy.py` | Treat the overflow 500 as busy, `Retry-After` default 30; update the module docstring |
| `ocr-sidecar/tests/test_ocr_sidecar.py` | The two cases above |
| `layout-sidecar/app.py` | Forward busy upstream answers as 503 |
| `layout-sidecar/Dockerfile` | Copy `common/upstream_busy.py` into the image |
| `layout-sidecar/tests/test_layout_sidecar.py` | The layout cases above |

## Docs to update

- `docs/sidecar-protocol.md`: the `503` paragraph (the overflow 500 is busy; other 500/502/504 stay `502`).
- `docs/CHANGES.md`: one entry.

## Open questions

1. **Match the body (recommended), or treat every 500 as busy with a retry limit?** The second survives wording changes, but needs a limit that does not exist per status today.
2. **Should the consumer set `CADMUS_PARSER_MAX_RETRY_TIME`?** Recommended: yes. Without it, a lasting failure that returns this page holds jobs until their deadline.
   With it, the job fails visibly instead of finishing with a silently empty page.
3. **Send `Retry-After: 30`, or none?** `sidecar_call.py` uses the header instead of its exponential backoff, so every retry waits 30–36 s. Without it, the
   existing jittered backoff applies (up to 60 s).

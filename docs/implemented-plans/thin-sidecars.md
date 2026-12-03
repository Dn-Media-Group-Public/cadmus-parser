# Thin sidecars: no concurrency cap, upstream "busy" forwarded, the parser waits and retries

**Status: IMPLEMENTED (2026-12-03). See "Measured" and "Deviations" at the end; "Open questions" 1 and 3-5 were not settled by the user and were implemented as proposed.**
Found by a media end-to-end run (2026-12-03): a scanned handwritten PDF got Tesseract garbage because the OCR sidecar answered
`503 busy` to all 4 of its pages and the parser's OCR call gave up on the first 503.

## Problem / Goal

The `ocr-sidecar`, `asr-sidecar` and `caption-sidecar` are thin forwarders: one HTTP request in, one OpenAI-compatible call out, no decoding, no blob access.
Each nevertheless has an `asyncio.Semaphore(max_concurrent)` (default 4, `CADMUS_<F>_MAX_CONCURRENT`) and answers `503 busy` immediately when it is taken.

- It protects nothing in the sidecar: the proxy is idle while it waits for the model, and the request body is already buffered in memory *before* the check.
  It protects only the upstream model, which is not the sidecar's job: the model's own gateway rate-limits, and that is the signal to act on.
- It costs throughput (a slot is held for the whole model call, so 4 slots is about 1 to 2 pages per second for the whole stack) and, in the OCR parser client,
  it is a failure: `ocr.remote_ocr` has no 503 handling, so any 503 becomes `remote failed: HTTPError` and a Tesseract fallback.
- Real overload is invisible: an upstream 429/503 is flattened to `502 upstream failed (HTTPStatusError)`, which the parser treats as a hard failure (an ASR/caption *attempt*,
  an OCR Tesseract fallback), not as "wait and try again".

Goals:
1. Remove the cap from the OCR, ASR and caption sidecars, after a check (below) that they really are thin and the cap is not protecting the sidecar.
2. When the **upstream model** is busy (rate limited or overloaded), the sidecar forwards that as a `503` (with `Retry-After` when the upstream gave one) and the parser waits and retries.
3. The sidecars **stream** the request body to the upstream instead of buffering it, so memory per in-flight request is O(chunk), not O(body).
4. The parser has an optional **max retry time / max retries**. If set and exceeded because an upstream is busy, the **job fails with a rate-limit error** (no silent fallback). If unset, it keeps waiting.
5. `index.json` lists every file that failed to parse, for any reason (processor error, no processor, not reached because the job failed, rate limited).

Out of scope: the `layout-sidecar` keeps its cap and `503 busy`. It runs a local model (onnx / docling): CPU and RAM are real there, so the cap protects the sidecar.

## Design

### 1. Remove the cap (OCR, ASR, caption)

- Delete `busy = asyncio.Semaphore(...)`, the `if busy.locked(): return 503` branch and the `max_concurrent` parameter of `make_app`/`app_from_env` in the three `app.py`.
- Delete `CADMUS_{OCR,ASR,CAPTION}_MAX_CONCURRENT` from the docs and config. `overlay.py`: `SIDECARS` goes from `(timeout, max_body, concurrent)` to `(timeout, max_body)` for those three;
  the layout entry keeps its third element. The overlay stops generating the variable for them (a user-set one is ignored silently like any unknown variable: it is only a cap, removing it cannot break a stack).
- Keep `CADMUS_<F>_MAX_BODY` and the `413`/`415` checks: they validate input, they are not concurrency control.
- Each sidecar still serves any number of requests at once; there is no queue and no per-sidecar limit.

### 1b. Stream the body (OCR, ASR, caption)

Today each app does `await request.body()` and then builds a second copy (base64 data URL in the chat message, about 1.4 times the body, or a multipart body for ASR). Neither is needed:

- Read the incoming body with `request.stream()` and send the upstream request with an async generator: JSON prefix, base64 of each chunk (chunks a multiple of 3 bytes, so the base64 stays aligned), JSON suffix.
  ASR: the same for the multipart upload (boundary and part headers are known up front). Memory per request is about one chunk (64 KB) regardless of body size.
- Send an explicit `Content-Length` (base64 length is `4*ceil(n/3)` plus the known prefix/suffix, computed from the incoming `Content-Length`), not `Transfer-Encoding: chunked`, which some gateways reject or buffer.
- An upstream error or 429 ends the generator, httpx closes the connection, everything is freed, and the sidecar returns the mapped error at once. (A gateway that only answers after reading the whole body still costs the bandwidth, not the memory.)
- Validation: `413` from the incoming `Content-Length` before reading anything; if there is none, count bytes while streaming and abort over the limit. `415` from the declared content type, or magic bytes in the first chunk.
- One shared helper in `common/` (e.g. `common/stream_body.py`) used by the three apps. Test: the streamed bytes are identical to what the buffered code built (including a body whose length is not a multiple of 3).
- The parser still holds the body, as it must to resend it on retry; that is already bounded by its workers per job.

### 2. The check: the sidecar is thin and the cap is not protecting it

A gate, done **before** the deletion lands, and then kept as a regression test.

`scripts/check_thin_sidecar.py` (or a test next to each sidecar's tests, whichever is simpler; one parametrised file): start the real sidecar app under uvicorn in a subprocess,
against a stub upstream (a tiny local server answering `/chat/completions` after a fixed delay, no network), and drive it with N concurrent requests with realistic bodies
(OCR/caption: 2 MB JPEG, ASR: 1 MB ogg). Record, for N = 4, 50 and 200:

- **Concurrency reaches the upstream**: the stub sees all N requests in flight at once (peak in-flight == N). This is what removing the cap changes, and it is the regression test:
  it fails if anyone puts a cap back.
- **Sidecar CPU**: process CPU time per request, and CPU % while the N requests are in flight.
- **Sidecar memory**: peak RSS at N versus the idle RSS. With streaming (1b) this should be flat in N (about N x chunk size, not N x body).
- **Latency added by the sidecar**: request time minus the stub's delay.

Expectation (proposed thresholds, to be confirmed by running it; see Open questions): added latency under 50 ms, CPU well under one core, and peak RSS growth that stays near N x chunk size
(streaming) with no surprise. If the numbers show the cap *was* protecting the sidecar (for example memory growth that tracks body size, or CPU saturation),
the removal stops there and is redecided with the numbers in hand.

Known by reading the code: the body is buffered in full before the semaphore check, so the cap never bounded the body memory, only the 1.4 times base64 copy. Run the script on the current (buffered) sidecars
for the baseline, and again after 1b: the difference at N = 200 is the evidence that streaming removed the memory concern.

### 3. Upstream busy is forwarded

In the three sidecars, where `r.raise_for_status()` currently turns every upstream failure into `502 upstream failed (<ExceptionName>)`:

- Upstream status **429** or **503** (the model or its gateway says it is busy) becomes **`503 {"error": "upstream busy"}`**, with `Retry-After: <seconds>` copied from the upstream header when it is
  a number of seconds (an HTTP-date, or no header, means no `Retry-After`; the parser then uses its own backoff).
- Every other failure keeps its current mapping (`502`, `TokenError` 502). 502/504 from the gateway are *not* treated as busy: they are errors, and cadmus's existing fallback profiles and attempt counts
  are the answer to those.
- A forwarded busy is a call that never consumed model capacity: **no usage row** (as for `TokenError`). It is logged (one line: feature, profile, upstream status, retry-after).
- One mapping function in `common/` (next to `usage.py` and `upstream_auth.py`, e.g. `common/upstream_busy.py`: `busy_response(r) -> JSONResponse | None`), used by the three apps, so the rule exists once.
- `docs/sidecar-protocol.md`: `503` is redefined from "this sidecar is at its concurrency limit" to "busy, retry later: the upstream is rate limiting or overloaded", with the optional `Retry-After`.
  The layout sidecar's own `503 busy` has the same meaning to a client, so the parser side is one rule.

### 4. The parser waits and retries (one implementation, all four clients)

Today the 503 wait loop exists as three copies (`asr.call`, `caption.call`, `layout.call`) and not at all for OCR (`ocr.remote_ocr`).

- New `server/cadmus_parser_server/sidecar_call.py`: `post(url, body, headers, timeout, feature)` doing the `urllib` POST and, on `503`, sleeping and retrying; every other `HTTPError` and every other
  exception propagates unchanged. `asr.call`, `caption.call`, `layout.call` and `ocr.remote_ocr` become thin users of it (their return type handling stays where it is).
- Wait: **full jitter**: a uniform random wait in [0, backoff], backoff = `BUSY_WAIT` x 2^n (e.g. 3, 6, 12, 24 s), capped per wait, so concurrent workers do not retry in lockstep.
  If the sidecar forwarded a `Retry-After`, wait that plus a small random amount (0 to 20 %). A 503 is **not an attempt** (as today: it does not count against `max_attempts` of the ASR/caption processors).
- **Retry limit, set on the parser** (not per feature): `CADMUS_PARSER_MAX_RETRY_TIME` (total seconds spent waiting on busy responses for one upstream call) and `CADMUS_PARSER_MAX_RETRIES` (number of busy responses
  for one call). Both optional; **unset means wait indefinitely** (they replace the per-feature retry count `BUSY_RETRIES = 5` and the proposed `BUSY_TIMEOUT`). `CADMUS_<F>_BUSY_WAIT` stays as the first wait.
- **When a set limit is exceeded, the job fails with a rate-limit error.** `sidecar_call.post` raises `RateLimited` (carrying feature, waited seconds, retries, last status); it is *not* caught by the existing
  fallbacks: no Tesseract fallback for OCR, no fallback profile for ASR/caption, since those would hit the same busy upstream. Applies to every client of `sidecar_call`, including the layout sidecar's own
  `503 busy` (one rule on the parser side).
- **How it fails the job (checked against the code; today nothing upstream-caused ever fails a job).** Every other error is soft: `worker.Runner.run_file` catches any `Exception` from a processor and leaves a note
  (`worker.py:231`), and the layers below do the same (`ocr.poor_fallback`, `page_ocr`, `parse.py:209`, `asr.attempts`, `caption`, `layout.detect`, `media_decode.py:248`). Even "ASR got no text from any chunk"
  (`asr.py:274`) is only a note. The only job-level failures are a processor cycle (`sinks.fatal` + exit 2 in `worker.main`), a timeout, a protocol or store error. The wrapper turns a non-zero worker exit into
  `status.json` `{"status": "failed", "error": "parser exited with <rc>: <worker_error>"}` (`wrapper.py:586`); `error` is free text, there are no error codes. So:
  - `RateLimited` derives from `BaseException`, not `Exception`, to get through all those catch-alls; `Runner.run_file` must not swallow it.
  - It crosses the worker thread pool (`worker.py:195`) through the futures' `result()`; a test covers a `RateLimited` raised inside a pool thread.
  - `worker.main` catches it, calls `sinks.fatal("rate limited: <feature> still busy after <n> s / <k> retries")` and exits with a dedicated code (3).
  - The job's error is then `parser exited with 3: rate limited: ...`. Clients match on that text prefix; documented in the result/status docs.
- The OCR note names the status: `remote failed: HTTPError` becomes `remote failed: HTTPError 503` (the code is kept for any `HTTPError` other than a busy 503, which now only ends in `RateLimited` or success), so the next time a log line shows what happened without reading sidecar logs.
- With no cap, parse jobs now run their OCR/caption/ASR workers (4 per job, several jobs) straight at the gateway; the gateway's 429 is what paces them, through this mechanism. That is intended.

### 5. `index.json` lists every file that failed to parse, whatever the reason

Today a failure is a free-text note on the file's entry (`worker.py:232`, `:234`), and the docs even say "not parsed (no processor)" is not a failure (`output-examples.md`). A client cannot tell a parsed file from a failed
one without reading notes. Decided: `index.json` gets a top-level **`failed`** list, one item per input file (or archive member) that has no parse result, with a machine-readable kind and a reason:

```json
"failed": [{"file": ["scan.zip", "page-3.pdf"], "kind": "error", "reason": "ocr: ... (RuntimeError: ...)"}]
```

- `kind`: `error` (a processor raised and no processor claimed the file; this includes ASR "no text from any chunk"), `no_processor` (nothing accepted the file), `not_reached` (the job ended first: rate
  limit, timeout, worker crash; `reason` is the job's `error`), `rate_limited` (the file's own call hit the retry limit; the first file to hit it, the job ends there).
- Not a failure, only a note (unchanged): degraded but produced output (Tesseract instead of the remote OCR, an ASR chunk salvaged, a figure not captioned). The test is "the file has no parse result", not "something went wrong".
- Worker side: `Sink.fail(kind, reason)` (a new protocol record `{"address": [...], "failed": {...}}`), called by `Runner.run_file` after its processor loop when the file is unclaimed and a processor raised (or none accepted it);
  the per-processor "not parsed" note stays. Each top-level input also gets a `{"address": [...], "done": true}` record when its tree has been run.
- Wrapper side: `Index` collects the failures (same `max_entries` cap, same note when capped). On a failed job, `finish` adds `not_reached` for every input without a `done` record (an archive's unreached members are
  not listed: the archive is the entry), and the `rate_limited` one for the file that was running. `index.json` is written before `status.json` as now, so a client that sees `failed` status always finds it.
- Everything in `failed` is untrusted like the rest of `index.json` (length caps on `reason`).
- A successful job can have a non-empty `failed` list; `status` `done` still means the job ran to the end.

### Tests

- `ocr-sidecar/tests`, `asr-sidecar/tests`, `caption-sidecar/tests` (existing files, using the `transport=` stub): upstream 429 -> 503 with and without `Retry-After`; upstream 503 -> 503; upstream 500 -> still 502;
  no usage row for a forwarded busy; N concurrent calls all reach the stub (no cap).
- `server/tests/test_ocr.py`, `test_asr.py`, `test_caption.py`: a sidecar stub answering 503 twice then 200 is waited out (the OCR case is new and is the bug from the e2e run); `Retry-After` is honoured;
  with `MAX_RETRY_TIME` or `MAX_RETRIES` set and exceeded, the job fails with `rate_limited` and no fallback runs (OCR: no Tesseract, ASR/caption: no fallback profile); with both unset a long run of 503s is waited out;
  waits are jittered (seeded `random` in the test, bounds asserted). The existing `BUSY_WAIT` monkeypatches in `test_asr.py`/`test_caption.py` move to the shared module.
- Worker/wrapper tests for Design 5: a processor that raises -> `failed` item `error`; raises but a later processor claims -> no item; nothing accepts -> `no_processor`; a job killed (rate limit, timeout)
  with two inputs unprocessed -> both `not_reached`, the running one `rate_limited`, and `index.json` is present; archive member failures carry the full address; cap respected.
- `common` test for the stream helper (byte-identical to the buffered body, length not a multiple of 3, `Content-Length` correct, `413` while streaming, upstream error mid-stream frees the request).
- The thin-proxy check (Design 2) as a committed script, run by hand before releasing, since it is a measurement, not a unit test (the concurrency assertion in the sidecar tests above is the part that runs in CI).

## Implementation order

1. Write and run the thin-proxy check against the *current* sidecars (cap in place) and record the numbers in this plan's "Measured" section. Gate: continue only if the numbers support removal.
2. `common/upstream_busy.py` and its tests; use it in the three sidecars (Design 3). Tests for the mapping.
3. `sidecar_call.py` and the four client call sites (Design 4), with the OCR test that reproduces the e2e failure first (fails before, passes after).
4. Stream the body (Design 1b) in the three apps, with the helper and its test.
4b. Remove the cap (Design 1) and the `SIDECARS` third element for the three features; add the no-cap concurrency test.
5. Re-run the thin-proxy check on the new sidecars; record in "Measured".
6. Docs. Move this plan to `implemented-plans/`, link it from `plans/index.md`/`implemented-plans/index.md`.
7. Consumer: re-run the media end-to-end test; the handwritten PDF must now show `ocr` usage rows and remote OCR on all 4 pages.

## Files to change

| File | Change |
|---|---|
| `ocr-sidecar/app.py`, `asr-sidecar/app.py`, `caption-sidecar/app.py` | remove semaphore, `max_concurrent`, `503 busy`; map upstream 429/503 via `upstream_busy` |
| `common/upstream_busy.py` (new) | `busy_response(r)`: 429/503 -> `503 {"error":"upstream busy"}` with `Retry-After` |
| `common/stream_body.py` (new) | streaming base64-JSON / multipart body generator with computed `Content-Length`, early `413` |
| `server/cadmus_parser_server/sidecar_call.py` (new) | the one POST-with-503-wait implementation (full jitter, `MAX_RETRY_TIME`/`MAX_RETRIES`, raises `RateLimited`) |
| `server/cadmus_parser_server/worker.py` | `RateLimited` (a `BaseException`) bypasses `run_file`'s catch-all and fails the job via `sinks.fatal` + exit 3; `Sink.fail`, `done` records |
| `server/cadmus_parser_server/wrapper.py` (`Index`, `Job.finish`) | collect `failed` items, add `not_reached`/`rate_limited` on a failed job, write `failed` into `index.json` |
| `server/cadmus_parser_server/ocr.py` | `remote_ocr` uses `sidecar_call`; note includes the HTTP status |
| `server/cadmus_parser_server/asr.py`, `caption.py`, `layout.py` | their wait loops replaced by `sidecar_call` (layout behaviour unchanged) |
| `server/cadmus_parser_server/overlay.py` | `SIDECARS`: no concurrency for ocr/asr/caption (layout keeps it) |
| `server/cadmus_parser_server/wrapper.py` | forward `CADMUS_OCR_BUSY_WAIT`, `CADMUS_PARSER_MAX_RETRY_TIME` and `CADMUS_PARSER_MAX_RETRIES` to the parser |
| `config.env.example` | drop `CADMUS_{OCR,ASR,CAPTION}_MAX_CONCURRENT`; add the two parser retry limits (commented out: unset = wait indefinitely) |
| `scripts/check_thin_sidecar.py` (new) | the measurement |
| tests as listed under Tests | |

## Docs to update

- `docs/reference.md`: remove `CADMUS_{OCR,ASR,CAPTION}_MAX_CONCURRENT` (rows ~128-129, 149); add `CADMUS_OCR_BUSY_WAIT`, `CADMUS_PARSER_MAX_RETRY_TIME`, `CADMUS_PARSER_MAX_RETRIES` (unset = wait indefinitely; exceeded = job fails `rate_limited`); the existing `BUSY_WAIT` rows describe the new wait.
  Result/status docs: the `parser exited with 3: rate limited` job error.
- `docs/reference.md` (`status.json` and `index.json`), `docs/processors.md` (the sink protocol: `fail`, `done`), `docs/output-examples.md` (the "not parsed (no processor)" example: now a `failed` item), `docs/client.md`
  (read `failed` to know which files have no result).
- `docs/sidecar-protocol.md` ("Errors and limits"): the meaning of `503`, `Retry-After`, and that a sidecar with no local compute has no concurrency limit.
- `docs/CHANGES.md`: removed variables (they were `CADMUS_*` and so part of the env-only config contract: see `implemented-plans/env-only-config.md`), new ones, the changed `503` meaning.
- Consumer media end-to-end checklist: add "handwritten PDF: remote OCR on every page, `ocr` usage rows" as an explicit pass check.

## Open questions

1. **Thresholds of the check** (Design 2): are "added latency < 50 ms, CPU < 1 core, RSS growth ~ N x chunk size" the right bar, and what N is realistic (parse jobs x workers is 16 today)? To be set after the first run of the script.
2. **Failed job and partial results** (Design 4, 5): jobs have no error codes, only the free-text `error`, so the rate-limit failure is `parser exited with 3: rate limited: ...` (above).
   A failed job already keeps `index.json`, `usage` and the artefacts uploaded so far (`wrapper.Job.finish`). Decided: `index.json` lists every file that failed to parse (Design 5), including the ones not reached.
   Open: `no_processor` becomes a `failed` item, which contradicts the current docs ("not a failure", e.g. stored `.bin` files); confirm that is wanted, or list those under a different key.
   Backoff 3/6/12/24 s is the starting point.
   (Decided: the retry limit is per upstream call, one page / audio file / image, not per job; a job with many calls can therefore wait longer than the limit in total.)
3. **Usage row for a forwarded busy**: none (proposed, it consumed nothing), or an `outcome: "busy"` row so rate limiting is visible in `status.json`?
4. **429 vs 503 only**: is that the full set of "upstream is busy" statuses on the shared model gateway? The e2e run also saw plain 502s from the OCR model; this plan leaves those as errors.
5. **Dedupe the four wait loops** (Design 4) is included because adding a fourth copy for OCR is worse; say if the plan should keep `layout.py` out of it.

## Measured

`scripts/check_thin_sidecar.py`, stub upstream delay 0.5 s, 2 MiB bodies (ocr, caption), 1 MiB (asr), one sidecar process on a 4-core arm64 box, load generator in one process.
Idle RSS 37 MiB. Columns: 200 / 503 answers, peak in flight at the upstream, sidecar CPU ms per request, peak RSS (VmHWM), median added latency (N=4 is the clean number;
at 50 and 200 the single-process load generator uploading 100-400 MB is itself the queue).

| | N | 200 | 503 | peak at upstream | cpu ms/req | RSS peak MiB | added latency ms |
|---|---|---|---|---|---|---|---|
| **before** (cap 4, buffered), ocr | 4 / 50 / 200 | 4 / 4 / 4 | 0 / 46 / 196 | 4 / 4 / 4 | 12.5 / 1.8 / 0.8 | 82 / 89 / 115 | 67 / n.a. / n.a. |
| **after**, ocr | 4 / 50 / 200 | all | 0 | 4 / 50 / 103 | 10.0 / 6.8 / 7.2 | 47 / 104 / 181 | 38 / 346 / 984 |
| **after**, caption | 4 / 50 / 200 | all | 0 | 4 / 50 / 104 | 7.5 / 7.0 / 7.2 | 47 / 105 / 184 | 39 / 353 / 962 |
| **after**, asr (chat) | 4 / 50 / 200 | all | 0 | 4 / 50 / 129 | 10.0 / 5.0 / 5.3 | 47 / 90 / 173 | 34 / 253 / 715 |

Reading: the cap was the throughput problem (46 of 50 and 196 of 200 requests refused). CPU is 5-10 ms per request, far below one core. Added latency at N=4 is 34-39 ms (under the 50 ms bar).
Streaming cut peak RSS at N=4 from 82 to 47 MiB. **Not met**: peak RSS is not flat in N (about 0.7 MiB per in-flight request, 145 MiB over idle at N=200, not N x 64 KiB = 13 MiB):
uvicorn/the kernel read ahead of the stream and httpx buffers on the upstream socket. It is still bounded by the body size and well below the buffered design (which holds the body plus
its 1.4x base64 copy, about 4-5 MiB per 2 MiB request, estimated, not measured), but the threshold in Open question 1 should be revisited with a real gateway. At N=200 the peak in flight
at the upstream is 103-129, not 200: the one-process load generator needs longer than the 0.5 s delay to upload 400 MB (a measurement limit, not a cap: the sidecar unit tests
assert peak == N for 12 concurrent calls). The "before" run was taken after the code was written (the gate was not run first), by stashing the change.

## Deviations from the plan

- Caption `multipart/mixed` (video windows, at most 20 frames) is read into memory and parsed as a whole; only the single-image case streams.
- A body without `Content-Length` is read (counted, capped) into memory first, since the upstream request needs one. No magic-byte check for `415` (the declared type only, as before).
- With a streamed body an `oauth2` 401/403 from the upstream is not retried (the stream is consumed); the cached token is dropped so the next call gets a fresh one.
- Worker records use the existing key `in` (not `address`): `{"in": [...], "failed": {...}}`, `{"in": [...], "done": true}`; the rate-limit fatal record carries `in` too, which is how `rate_limited` names its file.
- Synthetic members (chunks, windows) never produce `failed` items; their ancestor does when it has no result.
- `busy_response(r, feature, profile)` takes the two extra arguments for its log line; `sidecar_call.post` returns the response bytes.
- The layout client now also waits without the old 5-try limit (one rule); jitter replaces its linear backoff.
- Not done: step 7 (the consumer's media end-to-end re-run, needs the deployed stack).

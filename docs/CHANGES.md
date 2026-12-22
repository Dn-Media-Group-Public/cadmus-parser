# Changes and migration

## Skip already OCRed pages

See also: [Plan: Skip already OCRed pages](implemented-plans/skip-already-ocred-pages.md).

- **Changed default:** a scanned PDF page that already has a hidden text layer is no longer OCRed again; it gets the layout chain only. Set `reocr: true` on the `ocr` profile for the old behaviour.
- New: `options["page-ocr"]["ocred_min_words"]` (30); `already_ocred` in `images/<rel>/pages.json`.
- Rebuild the parser image and regenerate the overlay.

## Upstream overflow retry

See also: [Plan: Upstream overflow retry](implemented-plans/upstream-overflow-retry.md).

- Fixed: an upstream 500 whose body says `Please try again in 30 seconds` (overflow of a scale-to-zero service) is busy: the ocr, asr, caption and layout sidecars answer `503` with `Retry-After`, and the parser waits and retries.
- Fixed: the layout sidecar forwards an upstream 429 and 503 as `503` (they were `502`, never retried).
- Rebuild the ocr, asr, caption and layout sidecar images. Pages already left empty need a forced re-parse.

## Bulk parsing fixes

See also: [Plan: Bulk parsing fixes](implemented-plans/bulk-parsing-fixes.md).

- Changed: pages past `CADMUS_OCR_MAX_PAGES` are no longer cut from the output; only their OCR is skipped. `status.json` has `warnings` (`ocr_page_cap`).
- Changed: `mineru` usage records are in `unit: "tokens"` (was one `pages` per call).
- New: usage records have `duration_ms`.
- Fixed: the wrapper's sidecar calls ignore `HTTP_PROXY`; listing the sidecars in `NO_PROXY` is no longer needed.

## MinerU + LightOn OCR (breaking: Tesseract is gone)

See also: [Plan: MinerU + LightOn OCR](implemented-plans/ocr-models.md).

- Removed: Tesseract, `pytesseract`, the `tesseract-ocr*` packages of the ready-made image, and `CADMUS_OCR_LANGS`, `CADMUS_OCR_DEFAULT_LANGS`, `CADMUS_OCR_MIN_CONF`, `CADMUS_OCR_TESSERACT_TIMEOUT`. A job without an `ocr`
  profile now gets **no OCR text** (it used to get Tesseract's); a failed OCR call leaves the page text empty (`ocr_failed` in `pages.json`) instead of keeping Tesseract's text.
- Removed: the OCR tiers A/B/C, `text_cover`, `min_text_chars` (the option; `CADMUS_OCR_MIN_CHARS` stays, as the PDF text-layer threshold) and the full-page figure of a scan; `pages.json` lost `tier`, `text_chars`, `word_cover` and has
  `route`, `words`, `ocr_failed`, `layout_failed`. The layout gate (Tesseract >= `min_text_chars`) is gone: layout runs for every page when asked.
- Ignored: `options["ocr"]["langs"]` (one note); the parser no longer sends `X-Language`. `CADMUS_OCR_MAX_SIDE` defaults to 2048 (was 2000).
- New: features `ocr-route`, `ocr-frames`, `layout-image` (own sidecar instances: `CADMUS_OCR_ROUTE_PROFILES`, `CADMUS_OCR_FRAMES_PROFILES`, `CADMUS_LAYOUT_IMAGE_PROFILES`, networks `parse-ocr-route`, `parse-ocr-frames`, `parse-layout-image`
  in the stack file); layout engine `mineru`; ocr profile fields `prompt: ""` (verbatim, no text part) and `max_tokens`, response header `X-Truncated`; `options["page-ocr"]` `router_min_words`, `orient_min_score`, `max_black_frac`;
  redactions recorded as `kind: "redaction"` (figures.json, pages.json); crops rotated by the page orientation when the classifier is installed. Pages end with the figure links after the OCR text.
- New (optional): in-stack vLLM serving containers `CADMUS_SERVE_{LIGHTON,MINERU,ROUTE,GRANITE}`, `CADMUS_SERVE_IMAGE`, `CADMUS_SERVE_PLACEMENT`, `CADMUS_SERVE_<NAME>_ARGS`; the parser image now carries PaddleX and the orientation weights (+0.8 GB); the `openai-vlm` doctags parser accepts `<doc>`/`<ocr>` answers (granite-docling).
- `frame-ocr` entries have `conf: null` and `engine: "remote"`; a job with only `ocr-frames` runs it.

## Thin sidecars

See also: [Plan: Thin sidecars](implemented-plans/thin-sidecars.md).

- Removed: `CADMUS_{OCR,ASR,CAPTION}_MAX_CONCURRENT` (the layout sidecar keeps `CADMUS_LAYOUT_MAX_CONCURRENT`). A user-set one is ignored.
- Changed: a sidecar's `503` now means "busy, retry later" (the upstream model answered 429/503), with an optional `Retry-After`; the parser waits with jittered doubling backoff (`CADMUS_<F>_BUSY_WAIT`,
  now also `CADMUS_OCR_BUSY_WAIT`) instead of giving up after 5 tries, and OCR now waits too instead of falling back to Tesseract.
- New: `CADMUS_PARSER_MAX_RETRY_TIME`, `CADMUS_PARSER_MAX_RETRIES` (unset = wait indefinitely; exceeded = the job fails `parser exited with 3: rate limited: ...`).
- New: `index.json` has `failed` (files with no parse result). "not parsed (no processor)" is now a failure item.

## Env-only configuration (breaking, next major)

See also: [Plan: Env-only configuration](implemented-plans/env-only-config.md). No aliases: the old names stop working.

### Every variable now has the prefix `CADMUS_`

Add `CADMUS_` to every name below, with these exceptions:

| Was | Now |
|---|---|
| `PARSE_URL`, `PARSE_TOKEN` (client services) | `CADMUS_URL`, `CADMUS_TOKEN` |
| `PARSE_PROXY_ALLOW`, `PARSE_PROXY_HOST` | `CADMUS_PROXY_ALLOW`, `CADMUS_PROXY_HOST` (no `PARSE_`) |
| `PARSE_<F>_TABLE`, `PARSE_ASR_FALLBACK_TABLE`, `PARSE_CAPTION_FALLBACK_TABLE` | removed: generated by the overlay as `CADMUS_<F>_TABLE` (see below) |
| `MAX_ZIP_BYTES`, `MAX_ZIP_MEMBERS` (old fallbacks) | removed: use `CADMUS_MAX_ARCHIVE_BYTES`, `CADMUS_MAX_ARCHIVE_MEMBERS` |
| `<F>_ADMIN_TOKEN` | no longer set by you: derived, `CADMUS_<F>_ADMIN_TOKEN` is set by the overlay |

Renamed by adding the prefix: `WRAPPER_TOKEN`, `PROXY_TOKEN`, `IMAGE_PREFIX`, `IMAGE_TAG`, `REPLICA_ID`, `PARSE_REPLICAS`, `PARSE_MEMORY`, `PARSE_POOL_SIZE`, `PARSE_LIMITS`,
`PARSE_PASS_ENV`, `PARSE_TRACEBACKS`, `PARSE_BLOB_OPTIONS`, `PARSE_USAGE_MAX_CALLS`, `PARSE_UID_BASE`, `PARSE_SCRATCH`, `PARSE_MEMBER_WORKERS`, `PARSE_PORT`, `PARSE_CAPS_TEST`,
`MAX_PARSE_BYTES`, `MAX_PARSE_BYTES_{FILES,IMAGE,VIDEO,SOUND}`, `MAX_ARCHIVE_BYTES`, `MAX_ARCHIVE_MEMBERS`, `MAX_SYNTHETIC_MEMBERS`, `METADATA_{TIMEOUT,MAX_MEM,MAX_BYTES}`, and for each
feature `F` in `OCR`, `ASR`, `CAPTION`, `LAYOUT`: `<F>_PROFILES`, `<F>_TIMEOUT`, `<F>_BUSY_WAIT`, `<F>_MAX_BODY`, `<F>_MAX_CONCURRENT`, `<F>_PORT`, plus `OCR_LANGS`, `OCR_DEFAULT_LANGS`,
`OCR_MIN_CONF`, `OCR_MIN_CHARS`, `OCR_DPI`, `OCR_MAX_PAGES`, `OCR_MAX_SIDE`, `OCR_TESSERACT_TIMEOUT`, `LAYOUT_DEFAULT_CHAIN`, `LAYOUT_ALLOWED`, and the wrapper-to-worker
`<F>_URL`, `<F>_TOKEN`, `ASR_FALLBACK_*`, `CAPTION_FALLBACK_*`, `LAYOUT_CHAIN`. (Docker build args such as `MODEL_URL` of the layout-sidecar are unchanged.)

### The overlay reads only the environment

`python -m cadmus_parser_server.overlay` takes no arguments and `overlay(environ)` replaces `overlay(clients, ...)`.

| Was | Now |
|---|---|
| `--ocr` / `--asr` / `--caption` / `--layout` | set `CADMUS_<F>_PROFILES`: the sidecar is added when it is non-empty |
| `--client a --client b` (network `<client>-parse`, `PARSE_URL`/`PARSE_TOKEN` injected) | `CADMUS_NETWORKS=a-parse,b-parse`; your stack file attaches your services to those names (no definition) and sets their `CADMUS_URL` / `CADMUS_TOKEN` |
| `--dev-store host:port`, `--dev-store-network` | `CADMUS_DEV_STORE`, `CADMUS_DEV_STORE_NETWORK` |
| `--parser-image` | `CADMUS_PARSER_IMAGE` |
| `extra_env`, `network_names` (Python only) | removed |

### Profiles and tokens

1. Delete every `PARSE_<F>_TABLE`: the parser's table is generated.
2. Delete the `token` from every sidecar profile (the overlay refuses a profile with one) and every `<F>_ADMIN_TOKEN`: both are derived from `CADMUS_WRAPPER_TOKEN`.
   All tokens change on this upgrade, so redeploy everything together.
3. `CADMUS_<F>_PROFILES` now exists only on the sidecar.
4. The overlay file contains secrets: create it with `umask 077`, never commit or log it.
5. Deploy with the overlay last: `docker stack deploy -c docker-compose.parse.yml -c yours.yml -c overlay.yml ...`.
6. `config.env.example` documents every variable.

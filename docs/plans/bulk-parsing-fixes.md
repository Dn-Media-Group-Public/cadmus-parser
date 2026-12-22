# Bulk parsing: complete output and complete usage records

## Problem / Goal

Parsing many long scanned documents shows four faults:

1. A PDF with more scanned pages than `CADMUS_OCR_MAX_PAGES` (50) is cut there:
   all later pages vanish from the output, including their text layer.
2. The wrapper's usage registration goes through the egress proxy for any
   sidecar not listed in `NO_PROXY`. The proxy answers 503, the job runs on the
   profile token and nothing is recorded.
3. MinerU calls are recorded as one page with no tokens.
4. Usage records have no call duration, so a slow remote model cannot be told
   from too little concurrency.

## Design

### Page cap

In `pdf_markdown` the cap limits which pages are OCRed, not which pages are
output. Pages past it keep their text layer and their image objects are
extracted as on any page. The note says how many pages were not OCRed.

`status.json` gets `warnings: [{"code": "ocr_page_cap", "file", "pages_skipped"}]`
so a client need not parse note text.

### Sidecar calls never use a proxy

`wrapper.sidecar_call` uses `build_opener(ProxyHandler({}))`. Sidecars are
always internal. A `NO_PROXY` list in a consumer's stack file is then no longer
needed.

### MinerU tokens

The layout sidecar records `unit="tokens"` with prompt and completion counts for
`mineru`. How to get them from `mineru_vl_utils` is to be checked first; if the
client hides them, read the responses through its HTTP client, or else keep
`pages` and say so in the docs.

### Durations

Each usage record gets `duration_ms`, measured around the upstream call in every
sidecar. An added key, so existing readers are unaffected.

## Open questions

- Default for `CADMUS_OCR_MAX_PAGES`: keep 50, or raise it now that the excess
  is no longer lost? A higher cap must fit the job deadline (all OCRed pages at
  the slowest expected page rate) and the per-job file and tree size limits,
  since every page is rendered to disk before OCR starts. A job killed by a
  limit loses more than a capped one.

## Implementation order

1. Proxy bypass, with a test: `HTTP_PROXY` set, sidecar not in `NO_PROXY`,
   registration succeeds.
2. Page cap, with a test: cap 2, 4-page PDF, pages 3 and 4 keep their text and a
   warning is present.
3. `duration_ms` in all sidecars.
4. MinerU tokens.

## Files to change

| File | Change |
|---|---|
| `server/cadmus_parser_server/wrapper.py` | proxy bypass; `warnings` in `status.json` |
| `server/cadmus_parser_server/page_ocr.py` | page cap behaviour, warning |
| `common/usage.py`, `*-sidecar/app.py` | `duration_ms` |
| `layout-sidecar/app.py` | MinerU tokens |

## Docs to update

`docs/reference.md` (page cap, `status.json`), `docs/sidecar-protocol.md`
(`duration_ms`), `docs/CHANGES.md`.

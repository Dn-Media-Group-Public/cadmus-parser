# Versioning and upgrades

The repository is versioned with tags (`vMAJOR.MINOR.PATCH`); the two packages (`cadmus-parser`, `cadmus-parser-server`) and the images are versioned together.
A client pins a tag (a git submodule pointing at it works well).

`GET /version` on the wrapper returns the **API version** (`{"api": "1"}`): the wrapper HTTP API (`POST /jobs`, `POST /jobs/renew`), the `status.json` and
`index.json` shapes, the worker protocol and the sidecar protocol. Breaking changes bump the major version; additions (a new optional field, a new feature, a new
limit name) do not.

## Upgrade notes

- **next major**: every environment variable carries the prefix `CADMUS_`, the overlay CLI takes no arguments and reads the environment, sidecar tokens are derived and the parser's profile tables are generated. No aliases: see [CHANGES.md](CHANGES.md) for every rename and how to migrate. See also: [Plan: Env-only configuration](implemented-plans/env-only-config.md)

- **0.1.0**: first release, extracted from a client's own parser service. The wrapper takes two base URLs and per-side credentials instead of a job address; there is
  no GET of a job (read `status.json` / `index.json` from the output base); `index.json` is per input file and recursive; processors are entry points, ordered
  and dispatched per file; limits are per media class (`CADMUS_PARSE_LIMITS`, finite built-ins); renewals are pushed (`POST /jobs/renew`); sidecars speak
  `POST /process`; the ExifTool extension groups of the `files` processor are `Cadmus-<Format>` (formerly named after the first client).
- **next minor**: new optional profile mode `auth: oauth2` in the ocr/asr/caption sidecars (nothing existing changes); their images also copy `common/upstream_auth.py`. See also: [Plan: OAuth2 upstream auth](implemented-plans/oauth2-upstream-auth.md)
- **next minor**: new optional feature `layout` (list-valued profiles) with the `layout-sidecar` and the `page-ocr` processor; new `figures/<rel>/figures.json` and figure members of scanned PDFs and images; `options["ocr"]["langs"]` and `CADMUS_OCR_DEFAULT_LANGS`; `X-Language` on the ocr-sidecar. Nothing changes without a `layout` profile. See also: [Plan: Figure extraction](implemented-plans/figure-extraction.md)
- **next major**: Tesseract and its settings are removed, OCR is remote only, `pages.json`/`ocr.json` fields change, new features `ocr-route`, `ocr-frames`, `layout-image`: see [CHANGES.md](CHANGES.md) and [Plan: MinerU + LightOn OCR](implemented-plans/ocr-models.md)
- **next minor**: new operator variables `CADMUS_MAX_PARSE_BYTES_FILES`, `CADMUS_MAX_PARSE_BYTES_IMAGE`, `CADMUS_MAX_PARSE_BYTES_VIDEO`, `CADMUS_MAX_PARSE_BYTES_SOUND`; `CADMUS_MAX_PARSE_BYTES` is kept as their fallback. Behaviour change: `CADMUS_MAX_PARSE_BYTES` now also caps image, video and sound (default 2 GiB each). See also: [Plan: per-processor size caps](implemented-plans/parse-bytes-per-processor.md)

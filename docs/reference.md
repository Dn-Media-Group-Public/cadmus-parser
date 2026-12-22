# Reference

## Wrapper HTTP API

Every request carries `Authorization: Bearer <CADMUS_WRAPPER_TOKEN>`. Every non-2xx answer has a JSON body `{"error": "<string>", "traceback"?: "<string>"}`
(a `traceback` only when the operator set `CADMUS_PARSE_TRACEBACKS=1`). There is **no GET of a job**: read `status.json` and `index.json` from the output base.

### `POST /jobs`

```json
{"input":  {"url": "s3://bucket/some/prefix", "options": {"key": "...", "secret": "...", "token": "..."}},
 "output": {"url": "s3://bucket/other/prefix", "options": {"...": "..."}},
 "options":  {"<processor name>": {"...": "..."}},
 "features": {"<feature>": "<profile>"}}
```

- `input.url` / `output.url` are fsspec URLs, the two **base** URLs and all the wrapper knows about layout. The wrapper pulls everything under the input base
  (a prefix, or a single object, which is a one-file tree) into the parser's input directory, relative paths preserved, and uploads what the parser writes
  under the output base. It never interprets the URLs beyond that. Anything fsspec accepts goes through as given: see the [security guide](security.md).
- `input.options` / `output.options` are the credential for that side (an fsspec `storage_options` fragment), merged over `CADMUS_PARSE_BLOB_OPTIONS`, in memory only.
  The two sides may be different stores. A GCS downscoped token travels as `gcs_access_token` (a string; `cadmus_parser.wire` converts).
- `options` is **keyed by processor name**; a processor sees only its own entry. There is no `processor` field: every installed processor that accepts a file runs.
- `features` is `{name: profile}`; `ocr`, `asr`, `asr-fallback`, `caption`, `caption-fallback` and `layout` ship (primary and fallback model of [ASR](#asr) and [caption](#caption); [figure extraction](#figure-extraction)). `layout` alone takes **an ordered list of profiles** (a string is a chain of one; `[]` = the operator's `CADMUS_LAYOUT_DEFAULT_CHAIN`). Unknown name or profile, or a `layout` profile outside `CADMUS_LAYOUT_ALLOWED`: 400.
- No class or limit fields: the wrapper picks the media class itself and only the operator sets numbers.

Answers: `202 {"status": "running", "id": "<opaque job id>", "owner": "<ip:port>"}`; `400` bad body, unknown feature or profile, credential rejected or output base
unusable; `401`; `409` a job with the same **output base URL** is running (on this replica, or its `status.json` shows `running` with a fresh heartbeat);
`503` no free parser (every replica has its own uid pool). `owner` is the address of the replica that took the job as seen on the caller's network (the local
address of the connection the POST arrived on). Cache `(id, owner)` for renewals. `status.json` says `running` before the 202 is sent.

### `POST /jobs/renew`

`{"id": "<job id>", "options": {"<url>": {...storage_options...}}}`, sent to the `owner` address. Each key must equal the job's `input.url` or `output.url`
exactly as posted (otherwise 400); that side's credential is replaced, in memory. `200`; `404` unknown job (or the replica does not own it); `410` finished.
The wrapper keeps one filesystem per side and replaces it on renewal, so every operation started after a renewal uses the newest credential. A job that stops receiving renewals fails
when its current credential expires.

See also: [Plan: One filesystem per side of a job](implemented-plans/per-side-filesystem.md).

### `GET /version`, `GET /health`

`{"api": "1"}`; `{"ok": true}`.

## `status.json` and `index.json`

Written under the output base; `index.json` first, then `status.json`. Never listed inside the index. Example output trees per input kind: [output examples](output-examples.md).

```json
{"status": "running" | "done" | "failed", "owner_replica": "...", "updated": 1700000000.0, "error"?: "...", "traceback"?: "...", "usage"?: {"calls": [...], "truncated": false, "error"?: "..."},
 "warnings"?: [{"code": "ocr_page_cap", "file": ["<input path>", "<member path>"...], "pages_skipped": 12}]}
```

`usage` is written once the job ends (done or failed), only if the job asked for a feature whose sidecar reports usage (`admin_token` in its generated `CADMUS_<F>_TABLE`
entry). One record per upstream attempt, written by the trusted sidecar, never the processor: `{"feature", "profile", "model", "outcome": "ok" | "error" (a sidecar
may also use "invalid" | "blocked"), "unit": "tokens" | "audio_seconds", "input", "output", "duration_ms", "t"}` (`duration_ms`: time spent on the upstream call). At most `CADMUS_PARSE_USAGE_MAX_CALLS` records are kept (first ones),
then `truncated` is true. `error` means a sidecar could not be reached to register or collect: the job result is unaffected and the records of that feature are missing.
See also: [Plan: sidecar usage reporting](implemented-plans/03-sidecar-usage-reporting.md)

`warnings` is written once the job ends, only when there is one, so a client need not parse note text. `ocr_page_cap`: the file had more pages to OCR than
`CADMUS_OCR_MAX_PAGES`; `pages_skipped` of them were not OCRed. See also: [Plan: Bulk parsing fixes](implemented-plans/bulk-parsing-fixes.md)

The wrapper's calls to the sidecars never use an HTTP proxy.

`running` is rewritten every 10 s; a `running` older than 30 s means the wrapper is lost (the client library applies the rule: `Client.status`).

```json
{"files": {"<input path>": {"size": 123, "content_type"?: "...", "meta"?: {}, "notes"?: "...",
                            "outputs": {"<output path>": {"size": 45, "content_type"?: "...", "meta"?: {}}},
                            "files": {"<member path>": {"...same shape, for archive members...": null}}}},
 "failed": [{"file": ["<input path>", "<member path>"...], "kind": "error" | "no_processor" | "not_reached" | "rate_limited", "reason": "..."}],
 "notes"?: "<wrapper-level remarks>"}
```

- One entry per pulled input (also when nothing came out of it); input keys are relative to `input.url`, output keys to `output.url`. No outputs without an input.
  A fresh file per job: it is not merged with an existing one.
- `size` is the wrapper's own `fstat` for inputs and outputs; the size of an archive **member** is processor-claimed (it exists only in the parser's scratch).
- `content_type`, `meta` (an object of at most 2000 bytes as JSON, passed through) and `notes` (one string per entry, several joined with newlines) are declared
  by processors: **untrusted** and size-capped.
- Archives nest to 8 levels and `CADMUS_MAX_ARCHIVE_MEMBERS` entries; past either, a wrapper-level note says so and the job does not fail.
- `failed` lists every input file (or archive member) that has **no parse result**, whatever the reason; empty when there is none. `kind`: `error` (a processor raised and no
  processor claimed the file), `no_processor` (nothing accepted it, e.g. a stored `.bin`), `not_reached` (the job ended first: `reason` is the job's `error`; an archive's unreached
  members are not listed, the archive is), `rate_limited` (the file whose call hit the retry limit). Degraded output (a page whose OCR or layout call failed, a salvaged ASR chunk, an
  uncaptioned figure) is only a note, not a failure. A `done` job can have a non-empty `failed`. `reason` is untrusted and capped. See also: [Plan: Thin sidecars](implemented-plans/thin-sidecars.md)
- The reason a job failed is `error` in `status.json`, not in the index. A job stopped by `CADMUS_PARSER_MAX_RETRY_TIME` / `_MAX_RETRIES` has `error` = `parser exited with 3: rate limited: <feature> still busy after <n> s / <k> retries`; match on the prefix.

## The worker protocol

The parser writes one JSON object per line (at most 4096 bytes, one `write`) on a private dup of its stdout pipe; the wrapper validates every one.

| Record | Meaning |
|---|---|
| `{"in": ["a.zip", "docs/m.pdf"], "path": "parsed/x.md", "content_type"?, "meta"?}` | an output file of that input (one element per archive level); the file is under `<jobdir>/out/` |
| `{"in": [...], "info": {"content_type"?, "meta"?, "size"?}}` | about the input itself (`size` only counts for members) |
| `{"in": [...], "note": "..."}` / `{"note": "..."}` | a note on the entry / on the whole index |
| `{"in": [...], "warning": {"code": "ocr_page_cap", "pages_skipped": 12}}` | an entry of `warnings` in `status.json`; any other `code` is a protocol violation |
| `{"error": "..."}` | the worker could not start (a processor cycle); the job fails with this reason |

An unknown input, a bad path (absolute, `..`, outside the declared top-level directories, not a regular file, a symlink), a record that is not JSON, too long,
or too many (`max_records`) is a protocol violation: the job fails and the parser is killed. An output path is accepted once per job.
See also: [Plan: Bulk parsing fixes](implemented-plans/bulk-parsing-fixes.md)

## Processor entry points

Group `cadmus_parser.processors`; see [How to write a processor](processors.md).

## Stack file

`docker-compose.parse.yml` is a swarm stack file (deploy with `docker stack deploy -c docker-compose.parse.yml -c overlay.yml ...`). It defines:

- `parser`: the wrapper; capabilities `SETUID SETGID CHOWN KILL SETPCAP` only (the entrypoint drops the rest and sets `no_new_privs`); networks `parse-egress`, `parse-ocr`
  (both `internal`); `CADMUS_PARSE_REPLICAS` replicas, each with its own uid pool.
- `blob-sidecar`: squid with Basic auth on every request, behind iptables rules for its own uid (public internet only; `CADMUS_PROXY_ALLOW` = space-separated
  `host:port` exceptions, for a store inside your stack); networks `parse-egress` and `public`.
- the `public` network (the way out of the proxy); the same definition may be in your own stack file.

The overlay (`python -m cadmus_parser_server.overlay`) takes no arguments: it reads the environment (`config.env.example` lists every variable) and prints the stack file overlay.
Deploy with `docker stack deploy -c docker-compose.parse.yml -c yours.yml -c overlay.yml ...`, the overlay last. It adds:

- the networks of `CADMUS_NETWORKS` (comma or space separated), each defined `{driver: overlay, internal: true}`, with the `parser` on them. The library never touches a client service: your stack file attaches
  your services to those networks, by name and **without a definition** (`networks: { app-parse: }`; it validates only deployed together with the library's files, and the overlay's definition must come last to win),
  and sets their `CADMUS_URL=http://parser:8080` and `CADMUS_TOKEN` (= `CADMUS_WRAPPER_TOKEN`). Use one network per client: clients must not reach each other through the parser.
- `CADMUS_PARSER_IMAGE` as the image of `parser`; `CADMUS_DEV_STORE` (`host:port`, appended to `CADMUS_PROXY_ALLOW`) and `CADMUS_DEV_STORE_NETWORK` (default: the host name) for the egress proxy.
- a sidecar (`ocr-sidecar`, `asr-sidecar`, `caption-sidecar`, `layout-sidecar`) with its image, network and tables exactly when its `CADMUS_<F>_PROFILES` is set.
  The parser's table `CADMUS_<F>_TABLE` (`{profile: {url, token, admin_token}}`; `CADMUS_ASR_FALLBACK_TABLE` and `CADMUS_CAPTION_FALLBACK_TABLE` from the same profiles) is **generated**, not configuration.
  Sidecar tokens are derived: `token(feature, profile) = hex(HMAC-SHA256(key = CADMUS_WRAPPER_TOKEN, msg = "<feature>:<profile>"))`, `admin_token` with the profile `admin`; the same value goes into the sidecar's
  profile entry and the parser's table. A `token` in a profile entry is an error. The overlay therefore contains secrets: create it with restrictive permissions, never commit or log it.

Every secret goes only to the services that read it: the parser never gets a `CADMUS_<F>_PROFILES` (upstream keys), a sidecar only its own table and settings, `blob-sidecar` only the proxy token and allow list.
See also: [Plan: Env-only configuration](implemented-plans/env-only-config.md)

## Environment variables

| Variable | Used by | Meaning |
|---|---|---|
| `CADMUS_WRAPPER_TOKEN` | parser; clients as `CADMUS_TOKEN` | the wrapper's bearer token (a secret) |
| `CADMUS_PROXY_TOKEN` | parser, blob-sidecar | the wrapper's credential to the egress proxy; different from `CADMUS_WRAPPER_TOKEN` |
| `CADMUS_PROXY_HOST` | parser | `host:port` of the proxy (stack file: `blob-sidecar:3128`) |
| `CADMUS_PROXY_ALLOW` | blob-sidecar | `host:port` exceptions to "public internet only" |
| `CADMUS_PARSE_BLOB_OPTIONS` | parser | JSON fsspec options merged under every credential (endpoint ...); **no secrets** |
| `CADMUS_OCR_PROFILES` | ocr-sidecar (overlay builder) | JSON `{profile: {base_url, model, auth, ...}}`: the real definition of the engine; a sidecar exists when this is set. `reocr` (boolean, default `false`): OCR scanned PDF pages again that already have a hidden text layer (see [Images of PDF pages](#images-of-pdf-pages)). The parser's `CADMUS_OCR_TABLE` `{profile: {url, token, admin_token, reocr?}}` is generated from it (a table you write yourself sets `reocr` there). See also: [Plan: Skip already OCRed pages](implemented-plans/skip-already-ocred-pages.md) |
| `CADMUS_PARSE_USAGE_MAX_CALLS` | parser, sidecars | most usage records kept per job (default 20000) |
| `CADMUS_<F>_ADMIN_TOKEN` | sidecars | derived by the overlay (usage reporting); not set by you |
| `CADMUS_ASR_PROFILES`, `CADMUS_ASR_MAX_BODY`, `CADMUS_ASR_TIMEOUT` | asr-sidecar | its own profile table (see ASR below), usage reporting, caps |
| `CADMUS_CAPTION_PROFILES`, `CADMUS_CAPTION_MAX_BODY`, `CADMUS_CAPTION_TIMEOUT` | caption-sidecar | its own profile table (see Caption below), usage reporting, caps |
| `CADMUS_CAPTION_TIMEOUT`, `CADMUS_CAPTION_BUSY_WAIT` | parser (forwarded) | seconds per sidecar call (default 120); first wait on a 503 (default 3, doubling, jittered; see `CADMUS_PARSER_MAX_RETRY_TIME`) |
| `CADMUS_ASR_TIMEOUT`, `CADMUS_ASR_BUSY_WAIT` | parser (forwarded) | seconds per sidecar call (default 600); first wait when the sidecar answers 503 (default 3, doubling, jittered) |
| `CADMUS_OCR_BUSY_WAIT` | parser (forwarded) | the same for the OCR sidecar (default 3) |
| `CADMUS_PARSER_MAX_RETRY_TIME`, `CADMUS_PARSER_MAX_RETRIES` | parser (forwarded) | optional limits on waiting for a busy sidecar, per call (one page, audio file or image): seconds waited / number of 503s. Unset = wait indefinitely. Exceeded = the job **fails** with `error` starting `parser exited with 3: rate limited:`, no fallback runs. See also: [Plan: Thin sidecars](implemented-plans/thin-sidecars.md) |
| `CADMUS_LAYOUT_DEFAULT_CHAIN`, `CADMUS_LAYOUT_ALLOWED` | parser | (the parser gets `CADMUS_LAYOUT_CHAIN` = the profiles the job named, in order, `[{name, url, token}]`) profile names: the chain used when a job asks for `layout` without naming profiles; the profiles a job may name (unset = all, a one-name list forces that profile) |
| `CADMUS_LAYOUT_PROFILES`, `CADMUS_LAYOUT_MAX_BODY`, `CADMUS_LAYOUT_MAX_CONCURRENT`, `CADMUS_LAYOUT_TIMEOUT` | layout-sidecar | its own profile table (see Figure extraction below), usage reporting, caps |
| `CADMUS_LAYOUT_TIMEOUT`, `CADMUS_LAYOUT_BUSY_WAIT` | parser (forwarded) | seconds per sidecar call (default 120); first wait on a 503 (default 3, doubling, jittered) |
| `CADMUS_OCR_MIN_CHARS`, `CADMUS_OCR_DPI`, `CADMUS_OCR_MAX_PAGES`, `CADMUS_OCR_MAX_SIDE` | parser (forwarded) | a PDF text layer of at least this many characters (20) counts as a text layer; render DPI (200); pages OCRed per file (50; pages past it are still output, see [Images of PDF pages](#images-of-pdf-pages)); longest side sent to the models (2048) |
| `CADMUS_OCR_ROUTE_*`, `CADMUS_OCR_FRAMES_*`, `CADMUS_LAYOUT_IMAGE_*` | overlay / sidecar | the same variables as `CADMUS_OCR_*` / `CADMUS_LAYOUT_*` for the further sidecar instances of the `ocr-route`, `ocr-frames` and `layout-image` features (`_PROFILES`, `_TIMEOUT`, `_MAX_BODY`, ...) |
| `CADMUS_PARSE_POOL_SIZE` | parser | parsers per replica (default 4); a full replica answers 503 |
| `CADMUS_PARSE_UID_BASE` | parser | first pool uid (default 20000) |
| `CADMUS_PARSE_SCRATCH` | parser | scratch area (default `/scratch`; an anonymous volume) |
| `CADMUS_PARSE_LIMITS` | parser | JSON limits per class, below |
| `CADMUS_PARSE_PASS_ENV` | parser | extra variable names the parser process may see (processor settings, never secrets) |
| `CADMUS_PARSE_TRACEBACKS` | parser | `1`: tracebacks in `status.json` and error bodies |
| `CADMUS_PARSE_PORT` | parser | listen port (default 8080) |
| `CADMUS_REPLICA_ID` | parser | name in `owner_replica` (stack file: the task slot) |
| `CADMUS_PARSE_MEMBER_WORKERS` | parser | threads of `ctx.recurse_many` (default 4) |
| `CADMUS_MAX_SYNTHETIC_MEMBERS` | parser | cap of synthetic members (chunks, windows) per job (default 10000); see [processor handoff](implemented-plans/01-processor-handoff.md) |
| `CADMUS_MAX_ARCHIVE_MEMBERS` | parser | cap of nested index entries per job (default 50000), also used by the `files` processor |
| `CADMUS_MAX_PARSE_BYTES_FILES`, `CADMUS_MAX_PARSE_BYTES_IMAGE`, `CADMUS_MAX_PARSE_BYTES_VIDEO`, `CADMUS_MAX_PARSE_BYTES_SOUND` (each falls back to `CADMUS_MAX_PARSE_BYTES`; see [per-processor size caps](implemented-plans/parse-bytes-per-processor.md)), `CADMUS_MAX_PARSE_BYTES`, `CADMUS_MAX_ARCHIVE_BYTES`, `CADMUS_METADATA_TIMEOUT`, `CADMUS_METADATA_MAX_MEM`, `CADMUS_METADATA_MAX_BYTES`, `CADMUS_OCR_TIMEOUT`, `CADMUS_OCR_LANGS`, `CADMUS_OCR_MIN_CONF`, `CADMUS_OCR_MIN_CHARS`, `CADMUS_OCR_DPI`, `CADMUS_OCR_MAX_PAGES`, `CADMUS_OCR_MAX_SIDE`, `CADMUS_OCR_TESSERACT_TIMEOUT` | parser (forwarded) | settings of the default `files` processor |
| `CADMUS_PARSE_REPLICAS`, `CADMUS_PARSE_MEMORY` | stack file | replicas (default 1) and memory limit per replica (default 8g) |
| `CADMUS_OCR_MAX_BODY`, `CADMUS_OCR_TIMEOUT` | ocr-sidecar | its caps (see [the protocol](sidecar-protocol.md)); the ocr, asr and caption sidecars have no concurrency limit |

## Limits: `CADMUS_PARSE_LIMITS`

JSON, nested by class and then limit name:

```json
{"default": {"deadline_s": 600, "ram_mib": 6144},
 "video":   {"deadline_s": 3600, "ram_mib": 16384, "fsize_mib": 16384, "input_mib": 20480, "output_mib": 20480},
 "image":   {"ram_mib": 400}}
```

Classes: `video`, `audio`, `image`, `document`, `archive`, `other` (plus `default`, which applies to all). Names (the unit is part of the name):

| Name | Meaning | Built-in default (document, image, other) |
|---|---|---|
| `deadline_s` | wall clock per job, seconds; then the process group is killed | 600 |
| `ram_mib` | address space per parser, MiB (`RLIMIT_AS`); 0 = none, rely on the container limit | 6144 |
| `fsize_mib` | largest single output file, MiB (`RLIMIT_FSIZE`) | 4096 |
| `input_mib` | largest input tree, MiB; 0 = unlimited | 50 |
| `output_mib` | total uploaded for a job, MiB; 0 = unlimited | 4096 |
| `nproc`, `nofile` | process (thread) and open-file counts | 1024, 1024 |

`media-decode` writes a frame store (a 2 h video: about 100 MB with the default `540@10`, 1 GB more for `full@0.5` at 1080p) and may need more than the `video` deadline for long videos: raise `output_mib` and `deadline_s` of `video`. Options and outputs: [media-decode](processors.md#media-decode); `media` is its `top_dirs` entry. See also: [Plan: media decode](implemented-plans/02-media-decode.md)

Built-ins for `video` (3600 s, 16 GiB RAM, 16 GiB file, 20 GiB in/out), `audio` and `archive` (1800 s, 8 GiB RAM, 4 GiB input, 8 GiB output) are larger. **Every
built-in is finite, for every class**; `0` is accepted only when the operator writes it. A class has its built-in, overridden by `default.*`, overridden by `<class>.*`.

**The wrapper picks the class.** After pulling the tree it classifies each file by extension and, failing that, by its first 16 bytes against a built-in table of
magic numbers (nothing is decoded). The job runs under the **per-limit maximum over the classes present** (0 counts as the largest): a photo next to a video
gets the video's limits. A client that needs tighter limits splits the tree into one job per class itself. An archive counts as `archive` for itself and
everything in it (it is only unpacked inside the parser, under the limits already chosen): set `archive.*` generously.

`input_mib` is checked twice: before the pull, against the largest of any class (the operator's ceiling), from the object listing (the credential needs list
permission on the input base); after the pull and classification, against the job's own class, before the parser starts. The disk bound is
`input_mib` + `output_mib` + `fsize_mib`. A caller can neither pass nor raise a limit.

## ASR

`features: {"asr": "<profile>", "asr-fallback": "<profile>"}` (the fallback is optional) turns on transcription of audio and of video with sound. Needs `media-decode`
(its `audio.opus`) and `ffmpeg`. Options, `options["asr"]`: `chunk_seconds` (300; 0 = the whole file), `chunk_overlap_seconds` (30), `language` (unset: the model detects it),
`context` (names, terminology, topics; for a `transcriptions` model write it as transcript-style text), `workers` (4, capped by `CADMUS_PARSE_MEMBER_WORKERS`).

Output, `asr/<file.rel>/transcript.json` (the processors' own record: advisory; trusted cost data is the sidecar's usage record in `status.json`):

```json
{"language": "...", "speaker_scope": "full|partial", "duration": 3612.4,
 "chunks": [{"start": 0, "end": 330, "outcome": "ok|degraded|blocked|failed", "role": "primary|fallback|none", "model": "...", "attempts": 1, "reason": "...", "notes": []}],
 "segments": [{"offset": 12.4, "speaker": "Person 1", "text": "...", "chunk": 0}]}
```

`outcome` `degraded` = every model attempt for the chunk failed validation and the one with the most segments is kept; `blocked` = every attempt was blocked by the model's safety
filter; `failed` = no usable text and not (only) blocked. The job's `asr-split` raises (a note on the input's entry) only if no chunk has text. `speaker_scope` is `partial`
when two chunks' speaker labels could not be matched (no matchable speech in their overlap), so the same person may appear under several labels.

The `asr-sidecar` profile table (`CADMUS_ASR_PROFILES`): `{name: {base_url, model, backend: "transcriptions" (default) | "chat", auth: none|bearer|google|oauth2, api_key?, audience?, prompt?,
max_output_tokens? (chat, default 32768), audio_format? (chat, default "ogg"), response_format? (transcriptions, default "verbose_json"; "diarized_json" for speakers), form? (extra form fields)}}`.
It makes one upstream call and does no retry, validation or fallback. `chat` exists for languages without a diarization model (the audio goes to an audio-capable LLM, the answer is
JSON-schema constrained segments `{start: "MM:SS", speaker, text}`).

Known limitations: a compressed timeline goes undetected; retrying a blocked chunk on the same model never helps (only the fallback does, so the retry is skipped); a `transcriptions` backend
without diarization yields no speaker labels; speaker mapping across chunks depends on speech in the overlap.
See also: [Plan: ASR](implemented-plans/04-asr.md)

## Frame OCR

`features: {"ocr": "<profile>"}` or `{"ocr-frames": "<profile>"}` turns on `frame-ocr`: the remote OCR (the `ocr-frames` profile when the job has one, a small fast model, else its `ocr` profile) run over one
frame pass of a video's frame store ([media-decode](implemented-plans/02-media-decode.md)). Options, `options["frame-ocr"]`: `pass` (the stem of a `frame_passes` file such as `full-0.5`; default
the highest-resolution pass with fps <= 1, else the highest-resolution one), `change_threshold` (0.02; a frame whose downscaled grey image differs from the last OCRed one by less than this
mean fraction is not OCRed, it extends the current entry), `max_frames` (5000 OCR runs; a note on the input's entry says when it was reached, the output holds what was read before).

Output, `frame-ocr/<file.rel>/ocr.json`: `[{"t_start": 12.0, "t_end": 18.0, "text": "...", "conf": null, "engine": "remote"}]`; consecutive near-identical results (ratio >= 0.9) are one
entry, an empty result ends it. A failed frame call is an empty result and one note. Nothing is written for images, audio, or a video without a frame pass.
See also: [Plan: Frame OCR](implemented-plans/06-frame-ocr.md), [Plan: MinerU + LightOn OCR](implemented-plans/ocr-models.md)

## Caption

`features: {"caption": "<profile>", "caption-fallback": "<profile>"}` (the fallback is optional) turns on captions of images and of video keyframes by a vision model. Needs `media-decode`
(its keyframes, `web.png`) and, for scaling, `Pillow`. Options, `options["caption"]`: `max_side` (1536; frames are scaled down to this before sending), `window_frames` (20, at most 20;
consecutive keyframes captioned together), `workers` (4, capped by `CADMUS_PARSE_MEMBER_WORKERS`). An image is one unit, a video is one unit per window of keyframes.

Output, `caption/<file.rel>/captions.json` (the processors' own record: advisory; trusted cost data is the sidecar's usage record in `status.json`):

```json
{"kind": "image|video",
 "captions": [{"t_start": 0.0, "t_end": 94.2, "text": "...", "outcome": "ok|blocked|invalid", "role": "primary|fallback|none", "model": "...", "frames": [0, 1, 2]}]}
```

An image has one entry with `t_start = t_end = 0`; a window ends where the next begins (the last at the video's duration). Each unit is tried on the primary (twice on `invalid`, once on
`blocked`), then the fallback; a unit nobody captioned keeps `outcome` `blocked` (every attempt) or `invalid`, empty `text`, and is noted on the input's entry; it never fails the job.
The caption may use Markdown emphasis; the default prompt forbids raw HTML.

**Upstream auth of the model sidecars** (`ocr`, `asr`, `caption`; `auth` in each profile): `none`, `bearer` (`api_key`), `google` (ID token for `audience`) or `oauth2`, the OAuth2
client-credentials grant: `token_url`, `client_id`, `client_secret` (or `client_secret_env`: the name of an environment variable holding it, which wins), `scope?`, `audience?`
(sent as the `audience` form field), `token_auth?` (`post` default: credentials in the body; `basic`: HTTP Basic). The sidecar caches the token in memory per
(`token_url`, `client_id`, `scope`, `audience`), refreshes it when fewer than max(30 s, 10 %) of its lifetime remain (no `expires_in`: 60 s), and on a 401/403 from the model drops
it and retries once. `google` tokens are cached per `audience`, refreshed when google-auth no longer holds them valid, and a 401/403 drops them as for `oauth2`. A failing token endpoint answers `502 {"error": "oauth2 token: <status>"}` and writes no usage row. Missing `token_url`/`client_id`/secret fails the sidecar at start.
The pinned egress of the sidecar also allows the `token_url` host. See also: [Plan: OAuth2 upstream auth](implemented-plans/oauth2-upstream-auth.md), [Plan: Reuse the client's filesystem and the sidecars' Google ID token](implemented-plans/client-filesystem-reuse.md)

The `caption-sidecar` profile table (`CADMUS_CAPTION_PROFILES`): `{name: {base_url, model, auth: none|bearer|google|oauth2, api_key?, audience?, prompt?, max_output_tokens? (default 2048)}}`
(OpenAI-compatible chat completions, frames as `image_url` data URIs). `POST /process`: an image body (`image/*`), or `multipart/mixed` of up to 20 `image/*` parts with `X-Frame-Times`
(seconds, comma separated, one per part); answer `{text, finish_reason, block_reason, model}`. One upstream call, no retry, validation or fallback.
See also: [Plan: Caption](implemented-plans/05-caption.md)

## media-markdown

For an image, video or audio file decoded by `media-decode`, `media-markdown` writes `parsed/<rel>.md` (no `terse/`: it would hold nothing useful) from whichever of `asr`, `caption` and `frame-ocr` produced a result: one paragraph per item, in time order, no headings. A speech segment is `` `0:06` **B**: text `` (no name when the ASR gave none), a caption `` `0:08` _SCENE_: text ``, a frame-OCR entry `` `0:05` _ON SCREEN_: text `` (multi-line OCR text joined with ` / `). An image has no times: its caption, then its OCR text. Captions that were skipped or blocked leave no line. Nothing is written when no part exists; the file is still claimed, so `documents` never sees media. The three JSON outputs are unchanged.
An image's OCR runs here as page 1 (`page_ocr.image_markdown`): with `layout`, its figures become members `page-0001/fig-N.png` and `figures/<rel>/figures.json` is written.
See also: [Plan: media-markdown](implemented-plans/media-markdown.md), [Plan: Figure extraction](implemented-plans/figure-extraction.md)

## Figure extraction

**OCR pipeline** (all models remote; every `ocr`/`layout` call below is a sidecar). For each **scanned page** (a scanned PDF page, or an image file as page 1) the parser (1) optionally asks the `ocr-route` profile
(a small OCR model, the page at native size) to read it and counts the words of three or more letters: fewer than `router_min_words` (20) = an **image page**, otherwise a **text page** (no `ocr-route`
feature, or a failed read, = text page, with a note); (2) on a **text page** runs the `ocr` profile (the page text) and the `layout` chain (figure boxes) in parallel; on an **image page** the text is empty
(a note says so) and the boxes come from the `layout-image` chain only. Orientation: the whole page is classified once (`PP-LCNet_x1_0_doc_ori`, CPU, in the parser; used only when its score is at least
`orient_min_score` 0.6; skipped with no note when the classifier is not installed, with a note when it fails) and every crop, cut from the unrotated full-resolution page, is rotated by the angle.
A box whose crop is almost entirely black (at least `max_black_frac` 0.95 of its pixels below luminance `dark` 16) is a **redaction**: no file, no link, recorded with `"kind": "redaction"`.
The text is the `ocr` profile's, followed by the figure links `![](page-0003/fig-1.png)` in reading order (the OCR text has no positions). A call that fails never fails the parse: that part is empty,
a note names it, and `pages.json` sets `ocr_failed` / `layout_failed` for the page; a reply cut at the profile's `max_tokens` is kept with a note. `options["ocr"]["langs"]` is ignored (with one note): the
models detect the language themselves.

`features: {"layout": ["mineru"]}` (a chain; the first profile whose answer is *reliable* stands, the last one's stands whatever it is) finds the pictures on **scanned pages**
and keeps each as an image member that goes through the normal image chain (thumbnail, metadata, `caption`, OCR). Layout runs for every scanned page when the job asked for it (there is no text gate any more).
`layout-image` names the chain of the image route (e.g. `["granite"]`; no default). With no
`layout` feature (or no profile configured) nothing changes. A page goes to the next profile when a profile returned no region at all, or its confidence is below the profile's `escalate_below`
(the page-level `score` of the engine, else the mean of its boxes; defaults `yolo-onnx` 0.5, `docling-serve` 0.5, `openai-vlm` and `mineru` none), or on any error or 502; a 503 is waited out. The operator
decides which profiles exist, the default chain and the allowed set (`LAYOUT_*` above); the job picks its chain among them (`["docling"]` = Docling required, no silent fallback).

Options, `options["page-ocr"]`: `max_side` (2048, the page is downscaled for the models; crops are cut from the full-resolution page), `score_min` (0.3), `min_side` (64 px),
`min_area_frac` (0.01 of the page), `whole_frac` (0.95; for a standalone image file, not a PDF page: a figure covering this much of it is not extracted, it would be a re-encoded copy of the file), `max_figures` (30 per page), `max_figure_members` (per file; tightens the answering profile's own cap: `yolo-onnx` 2000, `docling-serve` 1000, `mineru` 1000, `openai-vlm` 200),
`workers` (4), `router_min_words` (20), `ocred_min_words` (30; see [Images of PDF pages](#images-of-pdf-pages)), `orient_min_score` (0.6), `max_black_frac` (0.95), `dark` (16).

Output: the crops are members of the real file, `doc.pdf.d/page-0003/fig-1.png` (`page-0001/…` for an image), in page order; `members` keeps each crop as
`original/<rel>`. `figures/<file.rel>/figures.json` (when anything was found): `[{"page", "label": "picture|table", "kind"? ("redaction"), "member" (null when not extracted), "bbox" [x0, y0, x1, y1] in pixels of the
full-resolution page, "page_size", "score", "profile", "engine"}]`. Notes name the profile that answered and any escalation (`d.pdf: page 3: layout docling (escalated from cheap)`). Past the cap the remaining figures are not extracted and a note says so. A `docling-serve` profile with `mode: full` also gives the page text
(reading order, headings, tables as Markdown, `![](page-0003/fig-1.png)` links) which **replaces** that page's `ocr` text, and tables as `page-0003/table-1.md` members; other profiles never change the page text.

#### Images of PDF pages

**OCR page cap.** `CADMUS_OCR_MAX_PAGES` limits which pages are OCRed, not which pages are output. A page past it keeps its text layer (nothing if it has none), its image objects
are extracted as on any page (also a full-page scan), and images extracted from a page that would have been OCRed are not OCRed either. A note and a `warnings` entry in `status.json` give the number of
pages not OCRed. An already OCRed page (below) counts against the cap when it runs layout; past the cap it keeps its text and, unlike other scans, its full-page bitmap is not extracted.
See also: [Plan: Bulk parsing fixes](implemented-plans/bulk-parsing-fixes.md), [Plan: Skip already OCRed pages](implemented-plans/skip-already-ocred-pages.md)

Per page: (1) a text layer's pdfium text is always the page text. (2) When the union of the page's image objects covers at least `min_object_cover` (0.9) of it, the page is a
scan: it is OCRed, unless it is already OCRed (below) (also with a text layer; the OCR text is appended to the layer text, not de-duplicated) through the page flow above; there are no tiers and no full-page figure: a photo page gets the
boxes of the image route (a whole-page box when it is a whole-page photo). (3) Every embedded image object of a non-scan page is extracted on its own at native resolution, text layer or not. All of them are figure members
(`label: "picture"`), captioned by the normal image chain when `caption` is on. Filtered out, with a note: area below `min_area_frac`, blank (pixel stddev below `min_stddev`, 2), a repeat within the file.
`max_figures` and `max_figure_members` apply.

**Already OCRed pages.** A scan page is already OCRed when its **hidden** text has at least `CADMUS_OCR_MIN_CHARS` (20) characters: text in an invisible render mode, or visible text behind an image
(visible text on top, such as a stamp, does not count). Unless the `ocr` profile has `reocr: true`, such a page gets no `ocr` and no `ocr-route` call. Its text is the existing text layer followed by the figure links.
The layout chain (figures, tables, redactions) still runs: `layout` when the hidden text has at least `ocred_min_words` (30) words, else `layout-image`. A `full` layout profile contributes only figure links
(its Markdown, tables included, is dropped). Without that chain the page is not rendered and yields no figures. The page is still a scan: its full-page bitmap is not extracted.
A note says `page N already OCRed: not re-OCRed`. Images and video frames are unaffected. A bad OCR layer is kept: `reocr` is the way out. Image transparency is not examined,
so text under a transparent overlay (a watermark on a born-digital page) counts as hidden; bounds of objects inside form XObjects are in the form's coordinates.

`images/<file.rel>/pages.json`: `[{"page", "coverage", "route": "text|image"|null, "words", "ocr_failed", "layout_failed", "candidates": [{"kind": "object|redaction", "member",
"skipped": null|"small"|"blank"|"duplicate"|"extract-failed"|"cap", "bbox"? (redactions)}], "already_ocred"? (true)}]`.
See also: [Plan: Page images](implemented-plans/page-images.md), [Plan: MinerU + LightOn OCR](implemented-plans/ocr-models.md), [Plan: Skip already OCRed pages](implemented-plans/skip-already-ocred-pages.md)

The `layout-sidecar` profile table (`CADMUS_LAYOUT_PROFILES`): `{name: {engine: yolo-onnx|docling-serve|openai-vlm|mineru, escalate_below?, max_figure_members?, ...}}` with `yolo-onnx`: `model_path` (a file in the image: weights are baked in at build time), `score_min?`, `input_size?`,
`classes?`, `label_map?`; `docling-serve`: `base_url` (directly, or a LiteLLM pass-through route), `auth`, `mode: layout|full`, `lang_map?`; `openai-vlm`: `base_url`, `model`, `auth`, `prompt?`, `format: json|doctags`, `max_tokens?`; `mineru`: `base_url`, `model`, `auth` (the OpenAI-compatible server of MinerU2.5; layout pass only).
See also: [Plan: Figure extraction](implemented-plans/figure-extraction.md)

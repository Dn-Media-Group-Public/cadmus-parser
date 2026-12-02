# Env-only configuration: one `CADMUS_*` variable set for the overlay builder and for runtime

**Status: IMPLEMENTED. Every decision below was agreed in discussion, including the assumptions listed under "Assumptions accepted".**

## Problem / Goal

Configuration is spread over three mechanisms that do not line up:

- `overlay.py` is driven by CLI flags (`--client`, `--ocr`, `--asr`, `--caption`, `--layout`, `--dev-store`, `--dev-store-network`, `--parser-image`) that restate
  what the environment already says (a sidecar is wanted exactly when its `<PREFIX>_PROFILES` is set). A consumer that needs more than the flags offer has to
  import `overlay()` from Python and wrap it, because `extra_env` and `network_names` have no flag.
- Variables carry no common prefix (`OCR_PROFILES`, `LAYOUT_ALLOWED`, `WRAPPER_TOKEN`, `IMAGE_TAG`, `PARSE_LIMITS`, `MAX_PARSE_BYTES`, ...), so they collide with a
  consumer's own configuration.
- An admin has to write what is not config: `PARSE_<F>_TABLE` (`{name: {url, token}}`, whose url the overlay already knows) and a `token` in every sidecar profile
  (which can be generated). The same name (`OCR_PROFILES`) also means two different tables, one in the parser and one in the sidecar.

Goal: **a CLI that only reads environment variables and derives everything from them; the same variables configure the overlay builder and the running
containers; all names carry one prefix; the admin writes only real configuration.** A `config.env.example` documents every variable.

## Design

### 1. Prefix: `CADMUS_` on every variable (agreed)

Every environment variable the library defines, reads or forwards is renamed with the prefix `CADMUS_`: the admin-facing ones, the variables the stack file and
overlay set in containers, and the wrapper-to-worker ones (`<F>_URL`, `<F>_TOKEN`, ...). Inside a container the code reads the `CADMUS_*` name **directly: no renaming
between deploy time and runtime** (`CADMUS_OCR_PROFILES` is read by the ocr-sidecar as it is). Examples: `CADMUS_WRAPPER_TOKEN`, `CADMUS_PROXY_TOKEN`,
`CADMUS_IMAGE_PREFIX`, `CADMUS_IMAGE_TAG`, `CADMUS_PARSE_LIMITS`, `CADMUS_LAYOUT_ALLOWED`, `CADMUS_OCR_PROFILES`, `CADMUS_ASR_TIMEOUT`, `CADMUS_MAX_PARSE_BYTES`,
`CADMUS_REPLICA_ID`. The client library reads `CADMUS_URL` and `CADMUS_TOKEN` (formerly `PARSE_URL` / `PARSE_TOKEN`). The inventory is made by grepping every `environ` / `os.getenv` /
`${...}` in the repository (implementation step 1), not by this plan.

**Breaking change, no aliases (agreed).** The old names stop working. `docs/CHANGES.md` (new, written when this is implemented) lists every rename and how to
migrate.

### 2. One admin table per feature; the parser's table is generated

- The admin sets `CADMUS_<F>_PROFILES` (`F` = `OCR`, `ASR`, `CAPTION`, `LAYOUT`): JSON `{profile: {base_url, model, auth, ...}}`, the real definition of the external
  model or engine (as today, minus `token`). This table lives **only on the sidecar**, never on the parser: it holds upstream API keys, and the parser can be
  compromised.
- **`PARSE_<F>_TABLE` and its `ASR_FALLBACK` / `CAPTION_FALLBACK` variants stop being configuration.** The overlay generates `CADMUS_<F>_TABLE` for the parser:
  `{profile: {url, token}}` with the profile names taken from `CADMUS_<F>_PROFILES`, `url` = `http://<f>-sidecar:8080` (known to the overlay) and the derived token below. The
  fallback tables (`CADMUS_ASR_FALLBACK_TABLE`, `CADMUS_CAPTION_FALLBACK_TABLE`) are generated from the same sidecar's profiles. These generated variables are not in
  `config.env.example`; the docs describe them as generated. The parser code keeps its behaviour (validate profile names, hand the worker only the requested profile).
- An admin who puts a `token` in a profile entry gets an error from the overlay (the field no longer exists, and a silent override would hide a stale config).

### 3. Sidecar tokens are derived (agreed)

`token(<feature>, <profile>) = hex(HMAC-SHA256(key = CADMUS_WRAPPER_TOKEN, msg = "<feature>:<profile>"))`. The overlay computes it and injects it into both sides: into the
sidecar's `CADMUS_<F>_PROFILES` (each entry gets its `token`, so the sidecar code is unchanged) and into the parser's generated table. Stable across redeploys, no new
secret for the admin. The generated overlay therefore contains secrets and must be treated as one (never committed, never logged). The sidecar's `admin_token`
(usage reporting) is derived the same way with its own message label (`"<feature>:admin"`); `CADMUS_<F>_ADMIN_TOKEN` is no longer set by the admin.
`CADMUS_PROXY_TOKEN` stays admin-set in this plan.

### 4. The overlay CLI reads only the environment (agreed)

`python -m cadmus_parser_server.overlay` takes **no arguments**, reads `os.environ` and prints the overlay YAML. `overlay(environ: Mapping[str, str]) -> dict` is the
function behind it (a pure function of a mapping, testable without touching the process environment).

| Was | Now |
|---|---|
| `--ocr`, `--asr`, `--caption`, `--layout` | a sidecar is added when its `CADMUS_<F>_PROFILES` is non-empty (and its image, network and generated tables with it) |
| `--client` (one network `<client>-parse` per client service) | `CADMUS_NETWORKS=a-parse,b-parse`: the networks the parser joins (below) |
| `--dev-store host:port`, `--dev-store-network` | `CADMUS_DEV_STORE`, `CADMUS_DEV_STORE_NETWORK` (default: the host name); the host:port is appended to `CADMUS_PROXY_ALLOW` |
| `--parser-image` | `CADMUS_PARSER_IMAGE` |
| `extra_env`, `network_names` (Python only) | removed |

### 5. Clients and networks (agreed)

The library never touches a client service. The consumer's own stack file attaches its services to networks and sets their `CADMUS_URL` (`http://parser:8080`) and
`CADMUS_TOKEN` (= `CADMUS_WRAPPER_TOKEN`) itself; whatever per-service env it needs is its own business. `CADMUS_NETWORKS` lists the network names; the overlay **defines** each
as `{driver: overlay, internal: true}` (isolation is the library's security property: clients must not reach each other through the parser's network) and adds the parser to
it. The consumer's stack file references those names **without a definition** (a network key with no body), so it validates only when deployed together with the
library's files (`docker stack deploy -c ... -c ...`, the only supported way). The names in the consumer's file and in `CADMUS_NETWORKS` must match exactly; `config.env.example`
says so. Verify the merge of an empty network key with the full definition with `docker stack config` during implementation.

### 6. Forwarding is per service; no secret reaches a container that does not need it (agreed)

The overlay and `docker-compose.parse.yml` pass each `CADMUS_*` variable only to the services that read it:

- **parser**: `CADMUS_WRAPPER_TOKEN`, `CADMUS_PROXY_TOKEN`, limits, `CADMUS_LAYOUT_DEFAULT_CHAIN` / `CADMUS_LAYOUT_ALLOWED`, `CADMUS_PARSE_BLOB_OPTIONS`, the `files` processor settings, and the **generated**
  `CADMUS_<F>_TABLE`s. Never a `CADMUS_<F>_PROFILES`.
- **each sidecar**: only its own `CADMUS_<F>_PROFILES` (with tokens filled in), `_MAX_BODY`, `_MAX_CONCURRENT`, `_TIMEOUT`, `_ADMIN_TOKEN` (derived). Never another sidecar's table or the wrapper token.
- **blob-sidecar**: `CADMUS_PROXY_TOKEN`, `CADMUS_PROXY_ALLOW`.

The static `docker-compose.parse.yml` stops declaring the `PARSE_<F>_TABLE` passthroughs (the overlay sets the generated tables).

### 7. `config.env.example` (agreed)

A new `config.env.example` at the repository root: every admin-facing `CADMUS_*` variable with an example value and a documentation comment (what it does, its default, whether
it is a secret, JSON values on one line and single-quoted). It also shows a worked set of profiles per feature. **The library never reads a real `config.env`**: a consumer copies
the example into its own configuration. The generated variables of 2 and 3 are not in it.

## Implementation order

1. Inventory every environment variable in the repository (code, Dockerfiles, `docker-compose.parse.yml`, tests, docs) and write the rename table that becomes `docs/CHANGES.md`.
2. Rename in code and tests: wrapper, worker, processors, `common/`, the four sidecars (their `start.py` / `app.py`), the client library, the entrypoints. One commit-sized change, no aliases.
3. Rework `overlay.py`: `overlay(environ)`, no arguments, sidecars from `CADMUS_<F>_PROFILES`, token derivation, generated parser tables, `CADMUS_NETWORKS`, `CADMUS_DEV_STORE*`,
   `CADMUS_PARSER_IMAGE`, per-service forwarding; remove `extra_env` / `network_names`. Tests: sidecar present/absent, derived tokens identical on both sides, an admin `token` is rejected,
   no `CADMUS_<F>_PROFILES` on the parser, no secret in a service that does not need it, `CADMUS_NETWORKS` defined `internal`.
4. `docker-compose.parse.yml`: prefix, drop `PARSE_<F>_TABLE` lines, per-service forwarding as in 6; check the merge with `docker stack config`.
5. `config.env.example`; check that every admin-facing variable the code reads appears in it (a test that parses the file and compares with the inventory).
6. Docs (below) and `docs/CHANGES.md`; move this plan to `docs/implemented-plans/`.

## Files to change

| File | Change |
|---|---|
| `server/cadmus_parser_server/overlay.py` | env-only; `overlay(environ)`; derived tokens; generated tables; networks |
| `server/cadmus_parser_server/wrapper.py`, worker, processors, `common/` | `CADMUS_` names; the generated `CADMUS_<F>_TABLE` |
| `ocr-sidecar/`, `asr-sidecar/`, `caption-sidecar/`, `layout-sidecar/`, `blob-sidecar/` | `CADMUS_` names (`app.py`, `start.py`, entrypoints) |
| `client/` | `CADMUS_URL`, `CADMUS_TOKEN` |
| `docker-compose.parse.yml` | prefix; remove `PARSE_<F>_TABLE`; per-service forwarding |
| `config.env.example` (new) | every admin-facing variable, examples and comments |
| `docs/CHANGES.md` (new) | renames, removed flags/variables, how to migrate (written once implemented) |
| tests under each package | renames; overlay and example-file tests |

## Docs to update

`docs/reference.md` (Stack file, Environment variables, each feature's profile table: `token` gone), `docs/quickstart.md` (client env and networks), `docs/client.md` (`CADMUS_URL` / `CADMUS_TOKEN`),
`docs/sidecar-protocol.md` (wiring, tokens), `docs/security.md` (derived tokens, the overlay file as a secret, tables never on the parser), `docs/parser-image.md`, `docs/versioning.md`
(upgrade note pointing at `CHANGES.md`; a major bump per its rules), `README.md`, `docs/plans/index.md`.

## Assumptions accepted

1. The wrapper-to-worker variables (`<F>_URL`, `<F>_TOKEN`, `LAYOUT_CHAIN`, ...) are prefixed too ("all names").
2. The sidecar `admin_token` (usage reporting) is derived like the other tokens, so `CADMUS_<F>_ADMIN_TOKEN` is no longer admin-set.
3. [Layout defaults in cadmus](layout-defaults-in-cadmus.md) cannot keep its `overlay.py --docling` flag: the docling sidecar is enabled from the environment (for instance a non-empty
   `CADMUS_DOCLING_*` variable). That plan is revised separately; this one does not edit it.
4. The generated overlay contains secrets: the docs say to create the file with restrictive permissions and never commit or log it.

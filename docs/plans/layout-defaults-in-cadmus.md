# Layout defaults in cadmus: a shipped default layout model and a docling sidecar

**Status: DRAFT. The model half (Design 1) is agreed in discussion; the docling half (Design 2, 3) is still a proposal. "Open questions" lists what is left to settle before implementation.**
Written from the consumer side (spider-hoarder wants `layout` = `onnx` then `docling` working out of the box on a localhost stack). The consumer
should only have to *name* profiles; it should not have to find model weights or write its own docling container.

## Problem / Goal

[Figure extraction](../implemented-plans/figure-extraction.md) ships the engines but not the things they need:

- `yolo-onnx` needs weights, baked in at build time through `MODEL_URL` / `MODEL_SHA256` / `MODEL_NAME` / `MODEL_LICENSE`. Every consumer must pick a model,
  check its licence and pin a hash. There is no default, so `layout-sidecar` built without arguments has an empty `/models` and the profile cannot work.
- `docling-serve` is "only called out to": a consumer has to run (and sandbox, and network-isolate) a docling-serve of their own and point `base_url` at it.

Goal: a stock cadmus deploy can enable `layout` with a cheap local tier and a Docling fallback, with no external endpoint and no consumer-owned Dockerfile.

## Design

### 1. Default layout model, in the `layout-sidecar` image (agreed)

Candidates, sizes and licences are surveyed in [layout models](../layout-models.md).

- **Default: PP-DocLayout-M** (PaddlePaddle; Apache-2.0 per its model card; ~24 MB; 23 classes). Chosen for a clean licence. DocLayout-YOLO, the model the first plan assumed, has AGPL-3.0 *code* and
  an Apache-2.0 *weights* card with no statement about the relationship, so it is not the default (it keeps working as an alternative source, below).
- **`MODEL_URL` is a git repo URL**, any host (a Hugging Face model URL is a git remote). **`MODEL_REV`** is an optional commit SHA used as the revision; the build fails if it does not exist.
  `MODEL_SHA256` is dropped: the pin is the original upstream source. `MODEL_NAME` / `MODEL_LICENSE` stay as the metadata recorded in `/models/README`.
- **The format is detected from the cloned content; the operator never states it.**
  - A `.onnx` file: used as is, copied to `/models/model.onnx`.
  - `inference.pdiparams` (PaddlePaddle format): converted at build time with `paddle2onnx` to `/models/model.onnx`.
  - Neither, or more than one candidate: the build fails with a clear message.
- **`git-lfs`** is installed in the build; a leftover LFS pointer file fails the build. GitHub-style release assets are not in git and are not a supported source.
- **Single-stage image.** `paddlepaddle` and `paddle2onnx` (both Apache-2.0) are installed only when a Paddle source is detected. They are local library/CLI code with no ports and no setuid, so they add no
  exposure beyond what the Python runtime already gives. The image-size cost of keeping them is unmeasured (they can be uninstalled in the same `RUN` after converting).
- **Other sources keep working** through the same args, e.g. an HF repo with a DocLayout-YOLO ONNX export (wybxc/DocLayout-YOLO-DocStructBench-onnx, 75 MB) with `yolo-onnx` and `input_size: 1024` in the profile
  (the default is 640, that export is `imgsz=1024`).
- **A new engine in `app.py`**, next to `run_yolo` (the weights alone are not enough: pre/post-processing lives in `app.py`). `run_yolo` letterboxes to a square, scales to 0-1 and feeds one tensor; `yolo_boxes`
  reads `(1, N, 6)` or `(1, 4+nc, N)`. PP-DocLayout takes a plain resize with mean/std normalisation, the extra inputs `im_shape` / `scale_factor`, and returns a different box layout. About 30-40 lines, plus a 23-class
  label map to our labels. Exact tensor names and output layout are unverified until the M conversion has been run. `yolo-onnx` stays as is.
- A documented stock profile naming the new engine and `/models/model.onnx` (engine name to decide).

### 2. A `docling-sidecar` service in cadmus (proposed, not yet discussed)

- New directory `docling-sidecar/`: an image running `docling-serve` (CPU), models baked at build time like the layout weights (no runtime downloads, consistent with the "nothing is downloaded at runtime" rule).
- It is a *sidecar of the layout-sidecar*, not of the parser: only `layout-sidecar` reaches it, over a new internal network (`parse-docling`, `internal: true`), so the sandboxed parser still has no route to it
  and docling-serve itself needs no egress at all.
- `overlay.py` grows `--docling` (implies `--layout`): adds the `docling-sidecar` service, the `parse-docling` network, and joins `layout-sidecar` to it.
- Stock profile: `{"docling": {"token": "...", "engine": "docling-serve", "base_url": "http://docling-sidecar:5001", "mode": "full", "lang_map": {...}}}`.
  `auth: none` is acceptable here because the network is internal and has one member; to be confirmed against the `upstream_auth` rules in [security](../security.md).
- Resource limits as env (`DOCLING_MEMORY`, default order of magnitude 6-8 GiB) and a `DOCLING_MAX_CONCURRENT` (default 1) since it is far heavier than the layout tier.

### 3. Chain default

`LAYOUT_DEFAULT_CHAIN` examples in the docs become `onnx,docling`, so "layout with no profile named" means cheap first, Docling on escalation.

## Open questions

Model (Design 1):

1. **arm64:** do `paddlepaddle` and `paddle2onnx` have arm64 wheels? The dev box is arm64, so a default build that cannot install them fails there. Unchecked; check before committing to M.
2. **Does PP-DocLayout-M convert cleanly** with `paddle2onnx`? Untested (community ONNX exports exist for S and V3, none found for M). Fallback if not: PP-DocLayout-S (5 MB, community ONNX export exists) or the DocLayout-YOLO ONNX export.
3. **Engine selection at run time:** the profile names the engine (status quo), or the build writes a marker next to `model.onnx` that the sidecar reads? The "operator does not state the format" rule applies to the build, not necessarily the profile.
4. **Disambiguation:** a repo with several model files (e.g. xberg-io/layout-models has three ONNX models) fails the build; add an optional `MODEL_SUBDIR` to pick one, or fail only?
5. **Class map:** the 23 PP-DocLayout classes to our labels (`title`, `text`, `picture`, `table`, ...), including which classes count as figures for cropping.
6. **Size:** the image-size effect of keeping `paddlepaddle` in the image (to measure), and whether to uninstall after converting.

Docling (Design 2, 3):

7. **docling-serve distribution:** build from the upstream PyPI package, or from the upstream CPU image pinned by digest? Image size (multi-GB with models) and arm64 availability both matter.
8. **Docling models offline:** which layout/table/OCR models are baked in, and does `mode: full` need EasyOCR/Tesseract inside docling for the scanned-page case, or can it use the OCR text cadmus already has?
9. **Auth between layout-sidecar and docling:** network isolation only (proposed) or a shared token as for the other sidecars?
10. **Default-on or opt-in:** is `docling-sidecar` part of the default `docker-compose.parse.yml` or only added by `--docling`? (Proposed: opt-in, like the other sidecars.)
11. **Usage reporting:** does `docling-sidecar` report usage to the wrapper like the model sidecars ([sidecar-usage-reporting](../implemented-plans/03-sidecar-usage-reporting.md)), or does `layout-sidecar` keep that role?

## Implementation order

1. Settle open questions 1-2 (arm64 wheels, an M conversion run) and 7-8 (docling distribution and models).
2. `layout-sidecar/Dockerfile`: `MODEL_URL` (git) / `MODEL_REV`, git-lfs, format detection, optional paddle2onnx step, default PP-DocLayout-M; drop `MODEL_SHA256`.
   A test that the built image's `/models/model.onnx` exists and loads, and that an ambiguous or pointer-file source fails the build.
3. `layout-sidecar/app.py`: the PP-DocLayout engine (+ class map) with unit tests on a recorded model output, like the existing `yolo-onnx` tests.
4. `docling-sidecar/` image + a smoke test (one page PNG in, regions out) through `layout-sidecar`'s `docling-serve` engine.
5. `overlay.py`: `--docling`, `parse-docling` network; `docker-compose.parse.yml`: the network.
6. Docs; tests (`overlay` unit test, sidecar tests).

## Files to change

| File | Change |
|------|--------|
| `layout-sidecar/Dockerfile` | git `MODEL_URL` / `MODEL_REV`, git-lfs, format detection, optional paddle2onnx, default model |
| `layout-sidecar/app.py` | PP-DocLayout engine and class map |
| `layout-sidecar/tests/` | engine test, build/format-detection test |
| `docling-sidecar/Dockerfile`, `docling-sidecar/...` | new image |
| `server/cadmus_parser_server/overlay.py` | `--docling`, service, network |
| `docker-compose.parse.yml` | `parse-docling` network |
| `server/tests/` | overlay test |

## Docs to update

`docs/reference.md` (Figure extraction: stock profiles, default chain, overlay flag), `docs/parser-image.md` (the models, licences, the git-source build args replacing `MODEL_SHA256`),
`docs/sidecar-protocol.md` (the docling sidecar), `docs/layout-models.md` (already written; link it from the above and mark the chosen default), `README.md` (layout table row),
`docs/security.md` (the new internal network), `docs/plans/index.md` (link this plan).

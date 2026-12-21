# Replace Tesseract with MinerU boxes + LightOnOCR text (remote)

**Status: IMPLEMENTED (code, tests, docs, spike and a check on 8 real pages; results in "Results" at the end).** The box model changed from Chandra to MinerU2.5-Pro when the guide
switched (Chandra's licence is restrictive); the `chandra` engine design that was agreed does not carry over as is, see Design 3 and "Open questions".
Source: `/home/redhog/figure_extraction/IMPLEMENTATION_GUIDE.md` ("workflow `mineru_lighton`"). Read its caveats before trusting its numbers: the truth was drafted by Claude, not human-checked; the text scorer
ignores structure (tables, headings); the box runs and the earlier Chandra runs are different hardware and page sets (23 pages on an L4), so differences of a few hundredths are noise; **boxes are worse than Chandra's**
(box F1 0.56 vs 0.73, pixel IoU 0.81 vs 0.87, mostly small figures); MinerU cropped 2 of 33 truth redaction boxes as figures; MinerU was run with `image_analysis=False` only; orientation was not run on the L4 machine, so the
crops of that run are unrotated; all numbers come from `transformers`, none from vLLM.

## Problem / Goal

Page text today comes from Tesseract, with a remote OCR only when Tesseract is "poor", and a pile of machinery around that: confidence/character thresholds, a BCP 47 -> Tesseract pack table, installed-pack
handling, a text-vs-photo gate, word-coverage tiers (page-images tiers A/B/C), and Tesseract packages in the parser image. Figure boxes come from the layout chain (yolo-onnx / docling / openai-vlm).

Goal: one pipeline for a page image. **MinerU2.5-Pro supplies figure boxes only; LightOnOCR-3-4B supplies all the text.** Tesseract and everything built around it are deleted. Figures are cut from the
original page and rotated upright using a page orientation classifier. All models are permissively licensed (the guide states Apache-2.0 for all; re-check each model card when pinning).

## Design

### 1. All models run remote, upstream by default (agreed)

LightOn ~9 GB (bf16) needs a GPU (on CPU it is impractically slow); MinerU is small (1.2 B, ~2.3 GB) and PaddleOCR-VL and Granite-Docling (258 M) are smaller; they can run on CPU (speed unmeasured, my estimate: MinerU tens of seconds to minutes per page), while the guide's runs put LightOn and MinerU together on one L4 (24 GB). The parser is sandboxed, capped at 8 GB, GPU-less and without egress, so **no model is loaded in the parser** (only the CPU orientation classifier, Design 4).
Every model is reached over an **OpenAI-compatible API** through the existing sidecars, and a profile is only `{base_url, model, auth, ...}`, the same shape as the existing `asr` and `caption` profiles. Two deployments use the same profile shape and differ only in `base_url` and `auth`:

- **Upstream (default):** the model is hosted behind the provider or gateway (e.g. LiteLLM) that already serves the operator's other models: `"base_url": "https://api.example.com/v1", "auth": "bearer"`. The provider must pass through what we depend on (image-only messages, empty prompt, `max_tokens`, `skip_special_tokens: false` for Granite). Page images leave the stack.
- **In-stack (cadmus ships it):** cadmus defines one serving container per model (image, pinned revision, model cache volume, healthcheck; **a GPU reservation only on LightOn, the one model that strictly needs a GPU**: the others are CPU containers; if step 1 finds MinerU or the router reader too slow on CPU, that model gets a GPU reservation too, decided from the measurement) in the generated overlay / stack file, **built and deployed only when its setting is on**, as sidecars exist only when their `CADMUS_<F>_PROFILES` is set. The profile then points at it: `"base_url": "http://serve-lighton:8000/v1", "auth": "none"`. The serving software is chosen **per model by us** (vLLM is the first candidate for all four; picked in step 1 from what actually works, one image per software), not by the operator. The container needs egress to fetch weights (or a pre-seeded volume), unlike the parser. Setting names are provisional (e.g. `CADMUS_SERVE_LIGHTON=1`); `config.env.example` shows them commented out beside the upstream profile.
  the in-stack variant commented out beside the upstream one.

Either way cadmus depends only on the OpenAI-compatible HTTP interface, so a profile can switch between the two without code change. **The guide ran everything with `transformers`; serving any of these models through vLLM or any other server is untested** (the MinerU card recommends vLLM, the guide did not try it).
Pin revisions in the serving containers we ship (and ask the provider to pin them upstream), `trust_remote_code` off: LightOn `b71010f095dc3735de7ee6b9969bff8f8f50b39a`; MinerU `opendatalab/MinerU2.5-Pro-2604-1.2B` **has no recorded revision in the guide** (the reference run used the latest), so one is chosen and recorded in step 1.

### 2. Text: `ocr-sidecar` with LightOn (agreed)

- A profile `{base_url, model: "lightonai/LightOnOCR-3-4B", prompt: ""}`. Today `p.get("prompt") or PROMPT` turns an empty prompt into the default; change to "`prompt` key present = used verbatim", and send **no text part**
  when it is empty (the guide: empty prompt = transcription mode). Default behaviour for profiles without `prompt` is unchanged.
- `X-Language` is no longer sent (LightOn has no language hint; the guide used none). The sidecar keeps accepting it for other profiles.
- `temperature: 0` (the guide: greedy); `max_tokens` is the profile's (new optional field, guide: 4096). When the upstream's `finish_reason` is `length` the sidecar adds response header `X-Truncated: 1`; the parser keeps the text and adds
  a note (`ocr: page N truncated at max_tokens`). The longest of the guide's 23 pages used 2892 tokens, and the guide warns that denser pages will not fit: size `max_tokens` for the operator's densest pages.
- Parser prep: RGB, longest side downscaled to **2048** (LANCZOS), never upscaled (`ocr.MAX_SIDE` default 2000 -> 2048, one function `_png` shared by both calls).

### 3. Boxes: new `mineru` engine in `layout-sidecar` (the engine swap follows the guide; how it talks to MinerU is open question 5)

- Profile `{engine: "mineru", base_url, model: "opendatalab/MinerU2.5-Pro-2604-1.2B", auth...}`.
- MinerU's protocol is not a single prompt: the guide uses `mineru-vl-utils` (`MinerUClient.two_step_extract`: a layout pass, then a per-block pass), prompts built into the client. Proposal: the sidecar uses that client with its
  HTTP/OpenAI-compatible backend against the operator's server (client only: Apache-2.0, no model, no GPU). **Unverified:** that the client has such a backend, that it passes our auth headers, and that it works against vLLM. If it has a layout-only
  call, use it (we discard all block content, so the per-block pass is wasted GPU time); the boxes come from the layout pass, but that they equal `two_step_extract`'s boxes is to be checked in step 1.
- Output per the guide: blocks `{type, bbox}` with `bbox` as **0-1 fractions of the page**, scaled to the sent image and clipped, boxes under 8 px dropped. Figure types (case-insensitive: `image, figure, diagram, chemical-block, picture, chart, seal,
  header_image, footer_image, map`; only `image` was seen in the guide's pages) map to the common label `picture`; every other type maps to `other`. MinerU's block text is discarded.
- Common response unchanged (`boxes`, `width`, `height`, ...). No `truncated` key: the client owns generation, and the guide reports no runaway for MinerU. The sidecar is **no longer a pure proxy** if it uses the client (it needs Pillow to crop blocks for the
  per-block pass, or none at all with a layout-only call); no local model either way. `escalate_below` for this engine: none (page-level score does not exist); `reliable()` in `layout.py` still treats "no box of any label" as unreliable.
- Existing engines (`yolo-onnx`, `docling-serve`, `openai-vlm`) and the chain/escalation stay as they are, so a deployment may still chain e.g. `mineru` -> `docling`. Whether `yolo-onnx` stays is outside this plan.
- **The layout gate is gone.** Layout runs for every page when the job asked for `layout` (it used to need Tesseract >= `min_text_chars`). Which engine a page gets is decided by the router (Design 7), not by a text gate.

### 4. Orientation, rotation and crops in the parser (agreed; the build is an unknown to test)

The box engine cannot see the page after the fact, so everything that needs the pixels stays in the parser, which already holds the page and does the cropping.

- `PaddlePaddle/PP-LCNet_x1_0_doc_ori` @ `d3b95a6dff5fe8a94f2748e12b61cb26818a0df8`, CPU, ~0.1 s/page, run on the whole page inside `ocr_page`. The weights are **baked into the parser image at build time**
  (`server/Dockerfile`; the parser has no egress and nothing is downloaded at runtime).
- `angle` (degrees the page is turned counter-clockwise) is used only when `score >= 0.6` (`options["page-ocr"]["orient_min_score"]`), else 0 (the guide saw spurious 90s at 0.38-0.42 on photos).
- Crops are cut from the **original, unrotated** page using the box, then `crop.rotate(angle, expand=True)`. The models see the unrotated page (rotating before OCR was not tested). Orientation is per
  page; a page mixing orientations can leave a crop wrong (a per-crop classifier was tried and was too noisy on small logos/photos). Applies to layout crops (any engine); the embedded-object extraction of page-images (non-scan pages) is unchanged.
  The guide validated orientation only with the earlier Chandra boxes, not with MinerU's.
- It runs in the parser process, so the classifier call is wrapped like any other page step: a load or predict failure means angle 0 and a note, never a failed page. It is loaded lazily, once per process.
- **The dependency conflict is an unknown, not a known problem.** The guide says Paddle's numpy/pillow pins conflict with the rest of its stack and advises a separate environment; PaddleX also needs the **non-headless**
  `opencv-contrib-python` (it checks for that exact package) and the system library `libgl1` (on the guide's L4 image only installable after `apt-get update`; missing `libGL` is why orientation was not run there). Here the shared environment is the parser stack
  (`markitdown[all]`, `rasterio`, `pillow-heif`, ...). A dry-run resolve in a scratch venv (Python 3.13, arm64) of `paddlepaddle` 3.2.2 + `paddlex` 3.8.0 (`numpy<2.4`) found no conflict, but that proves little.
  **It is decided only by a real test in the real parser image, on both architectures (step 1).** Fallbacks, in order: a separate venv inside the parser image, called as a subprocess; another 4-way orientation classifier; convert the model to ONNX at build and run it with
  onnxruntime (`paddle2onnx` 0.9.2 pins an old `onnx` that may not build on 3.13); put it in `layout-sidecar` instead; drop orientation (crops keep the page's orientation).

### 5. What is deleted

- `ocr.py`: `_tesseract`, `tesseract_result`, `poor_fallback`, `ocr_engine`'s Tesseract path, `TESS`, `resolve_langs`, `LANGS`, `DEFAULT_LANGS`, `MIN_CONF`, `TESSERACT_TIMEOUT`, the gate, the word-coverage computation.
- Env: `CADMUS_OCR_LANGS`, `CADMUS_OCR_DEFAULT_LANGS`, `CADMUS_OCR_MIN_CONF`, `CADMUS_OCR_TESSERACT_TIMEOUT` (wrapper pass-through, compose file, `config.env.example`).
- `server/Dockerfile` and `docs/parser-image.md`: `tesseract-ocr*` packages; `pyproject.toml`: `pytesseract`. The "OCR languages" section of `parser-image.md` becomes a short note that the models detect the language themselves.
- Job option `options["ocr"]["langs"]` is accepted and ignored with one note (not rejected, so existing consumers keep working).
- `CADMUS_OCR_MIN_CHARS` stays but only means "a PDF text layer with at least this many characters counts as a text layer" (`page_ocr`); it no longer judges OCR quality.

### 6. `config.env.example` documents the guide's models

The example file is the operator's reference, so it is updated to show exactly the guide's setup (names as the guide gives them; the `@revision` pins belong in the vLLM serving config, since a profile only names the served model):

- Parser section: the `CADMUS_OCR_LANGS`, `CADMUS_OCR_DEFAULT_LANGS`, `CADMUS_OCR_MIN_CONF` and `CADMUS_OCR_TESSERACT_TIMEOUT` lines are removed; `CADMUS_OCR_MIN_CHARS` is re-commented as the PDF text-layer threshold;
  `CADMUS_OCR_MAX_SIDE=2048` (the guide's size).
- Every example shows the upstream form active-style (`https://api.example.com/v1`, `bearer`, `api_key`) and the in-stack form (`http://vllm-...:8000/v1`, `auth: none`) as a commented alternative, per Design 1. The JSON below uses the in-stack hosts for brevity.
- OCR profile example becomes LightOn, with a comment that `prompt: ""` is deliberate (transcription mode) and that `max_tokens` bounds the page (truncation is noted):
  `CADMUS_OCR_PROFILES='{"lighton": {"base_url": "http://vllm-lighton:8000/v1", "model": "lightonai/LightOnOCR-3-4B", "prompt": "", "max_tokens": 4096, "auth": "none"}, "frames": {...a small fast model, see Design 9...}}'`,
  with a note pinning revision `b71010f095dc3735de7ee6b9969bff8f8f50b39a` (Apache-2.0).
- Layout profile example becomes MinerU:
  `CADMUS_LAYOUT_PROFILES='{"mineru": {"engine": "mineru", "base_url": "http://vllm-mineru:8000/v1", "model": "opendatalab/MinerU2.5-Pro-2604-1.2B", "auth": "none"}}'`,
  with a note that the revision pin (none recorded by the guide) goes in the serving config and that it is Apache-2.0; `CADMUS_LAYOUT_DEFAULT_CHAIN=mineru` and `CADMUS_LAYOUT_ALLOWED=mineru`.
  The sidecar comment about `_MAX_CONCURRENT` stays; `CADMUS_LAYOUT_TIMEOUT` / `CADMUS_OCR_TIMEOUT` examples are raised to the guide's order of magnitude (55 s/page sequential on an L4, 84 s/page average with the router; default 120 s may be tight on a busy GPU).
- Router profiles (Design 7): an OCR profile `"route": {"base_url": "http://vllm-paddle:8000/v1", "model": "PaddlePaddle/PaddleOCR-VL-1.8", "prompt": "OCR:", "native_size": true, "max_tokens": <a few hundred>, "auth": "none"}`
  (the guide: a few hundred tokens are enough to count words; PaddleOCR-VL hit the token cap on 2 of 23 pages when uncapped), and a layout profile `"granite": {"engine": "openai-vlm", "format": "doctags", "base_url": "http://vllm-granite:8000/v1",
  "model": "ibm-granite/granite-docling-258M", "prompt": "Convert this page to docling.", "auth": "none"}`. The `openai-vlm` engine already parses doctags (`<tag><loc_a><loc_b><loc_c><loc_d>`, 0-500 grid): **no new engine for Granite**.
  Two things to check on the existing engine in step 3: the request must keep special tokens (`skip_special_tokens: false`, the boxes are special tokens), and the profile needs a `max_tokens` cap (a Granite loop ran 172 s to 4096 tokens).
  The job names the role features (Design 7); `CADMUS_LAYOUT_DEFAULT_CHAIN` stays the chain for the text route.
- Both comments say that in-stack serving containers are shipped by cadmus but built and deployed only when enabled, that upstream is the default, and that output quality with either is untested until step 7.

### 7. The router (the guide's optional upgrade, chosen over a home-made fallback)

The guide: most of its evaluated pages are photos with no document text, and the router raised figure pixel IoU from 0.807 (MinerU + LightOn on every page) to 0.874, with CER 0.098 vs 0.089, on 23 L4 pages. Granite alone scored IoU 0.985 on the 9 image-only pages.
**It did not make the run faster**: 84 s/page vs 55 (one Granite page looped for 172 s). **Nothing in the guide fabricates a page-sized box**, so the parser does not either.

- **Read:** for each page image, one call to the `route` OCR profile (PaddleOCR-VL-1.8, prompt `"OCR:"`, the image at native size, no downscale, capped at a few hundred tokens).
- **Count:** words matching `[A-Za-z]{3,}` after stripping markup. `words >= 20` (`options["page-ocr"]["router_min_words"]`) -> **text route**, else **image route**. The guide's value is 8, but it counted after removing its test dataset's Bates numbers (`EFTA\d+`), a peculiarity of that dataset.
  This plan strips nothing (no special-casing of any stamp format). Real pages can carry small stamps, headers or footers (Bates numbers, `CONFIDENTIAL`, page labels, dates) that each add a few words, so the cutoff is the guide's 8 plus headroom for them. The default is deliberately conservative (20): a wrong "image" silently loses a page's text, while a wrong "text" only costs GPU time, which the guide found the router did not save anyway. Step 7 may lower it from our own pages.
- **Text route:** LightOn text + MinerU boxes in parallel (flow below).
- **Image route:** the page text is empty (a note says so) and the boxes come from the job's image-route layout chain, `granite` (boxes only, no LightOn, no MinerU); `picture` boxes only.
- **Wiring: separate features, one per role** (each a plain profile name or chain list, each served by its own sidecar instance of the same code, with its own profiles, network and timeouts): `ocr` (text: LightOn), `ocr-route` (the router read),
  `ocr-frames` (frame-ocr, Design 9), `layout` (text-route chain: MinerU), `layout-image` (image-route chain: Granite). Without `ocr-route` there is no router: every page takes the text route; without `layout-image` the image route yields no boxes. Feature names are provisional.
- **Router failure** (read fails, down, timeout) sends the page down the **text route** with a note: the guide says to send risky pages to the full path, and the cost of a wrong "image" is lost text.
- **Known costs, from the guide:** on the 23 pages all 12 text pages went the text route and 9 of 11 image pages stayed away from it (the other 2 took the full path, costing time, not text), but the threshold was tuned on the same pages, so that is optimistic and
  any real miss loses the page's text; scene text on photos (signs) is skipped; a Granite loop can hit the token cap. Raise `router_min_words` to trade cost for safety. The route and the word count go into `pages.json` (`route`, `words`).
- Orientation (Design 4) and crops apply to both routes. Frames never go through the router.

### 8. The page flow (`ocr.ocr_page`)

0. Router (7a). 1. Prep the image (above). Text route: run **in parallel** (two threads, independent upstreams) `remote_ocr` (LightOn) and, when the job asked for `layout` and the chain is configured, `layout.detect` (MinerU first). Image route: `layout.detect` with the image chain only.
2. Text = LightOn's text. Boxes = the chain's answer (`picture` boxes filtered by the existing `score_min`/`min_side`/`min_area_frac`/`max_figures`, **and a redaction guard: a box whose crop is almost entirely black is not a figure: it gets no image file and no markdown link, and is recorded in `pages.json` as `kind: "redaction"` with its box, so that withheld content stays visible downstream**, crops from full resolution, rotated by the page's orientation angle, Design 4).
   The guard needs the pixels, so it lives in the parser; the guide has neither built nor measured it, so the threshold (`options["page-ocr"]["max_black_frac"]`) is set from real pages in step 7. Start conservative (about 0.95 of pixels below a dark cutoff): a dark photo wrongly classed as a redaction is worse than a stray black crop kept as a figure.
3. Markdown: the guide's assembly. LightOn text with no positions, so figure links cannot sit inline: they are appended after the text sorted by `(y0, x0)`, numbered in the engine's order, degenerate boxes skipped. (Today a non-`full` profile already only adds members; a `full`
   profile's markdown, e.g. docling, still replaces the text and keeps its inline figures.)
4. **Failure never fails the parse** (agreed; the guide leaves the choice to the target system). Either call failing (down, timeout, token, 502) leaves that part empty with a note naming it: OCR failed -> page text empty (no local fallback; the figures are still Each failure also sets `ocr_failed` / `layout_failed: true` on that page in `pages.json`.
   produced); layout failed -> text without figures. 503 (busy) is waited out as today (`sidecar_call`).
5. A page with no OCR configured at all (`features.ocr` not asked) simply has no OCR text, as a job without `ocr` does today.

Small figures: the guide's box F1 is 0.56, so expect missed logos/signatures and some split or merged boxes.

### 9. frame-ocr: a cheap remote profile (agreed)

Frames go through the **`ocr-frames` feature** (Design 7): a cheap fast profile (e.g. a ~1B OCR VLM on the same vLLM), not LightOn (~20 s/page is unusable per frame). A job without `ocr-frames` uses its `ocr` profile for frames as well, as today. `config.env.example` shows a `frames` profile next to `lighton`.
`frame-ocr/<file>/ocr.json` loses `conf` (null) and `engine` is always `"remote"`; the dedup across time uses text only (check `frame_ocr.py` for any use of `conf`).

### 10. Dominant-image PDF pages: the router decides, no tiers

Today a scanned PDF page (image objects cover >= `min_object_cover`, 0.9) is sorted by Tesseract into tiers A/B/C and A/B get a full-page figure with layout never run. That is replaced by the router (Design 7) and nothing else:

- The tiers and everything behind them are deleted: `tier`, `text_cover`, `word_cover`, `options["page-ocr"]["min_text_chars"]` and the full-page-figure special case in `page_ocr.py`, `pages.json` and `reference.md`.
  `pages.json` gains `route`, `words`, and per-page `ocr_failed` / `layout_failed` booleans (Design 8, step 4).
- A scanned page is still *detected* by `min_object_cover` (it decides that the page is OCRed rather than using its text layer alone); what is done with it is the standard page flow (Design 8): a photo page goes the image route
  and gets Granite's `picture` box (a whole-page box when it is a whole-page photo), a text page the text route. A standalone image file goes through the same router.
- Non-scan pages (rule 3 of page-images: each embedded image object extracted on its own at native resolution) are not part of this and are unchanged.

## Open questions

1. **Router threshold and lost text.** (Decided: conservative default 20, no stamp stripping; see Design 7.) A real short text page of fewer than 20 words goes to the image route and loses its text. The guide lost none on 12 text pages, but tuned its threshold on the same pages. Re-check and set the final value in step 7.
2. **Role mapping in the wrapper.** (Decided: separate features per role, Design 7; each needs its own sidecar instance, network and compose entry. Feature names provisional.)
3. **No local OCR fallback** means a down OCR sidecar gives empty pages. (Decided: kept, but each failed call sets `ocr_failed` / `layout_failed: true` on that page in `pages.json`, besides the note, so a consumer can tell an outage from a page without text and re-run just those pages.) Re-evaluate retries if downtime matters.
4. **vLLM is untested.** Every number in the guide (router included) comes from `transformers`. Step 7 measures the real stack, vLLM and sidecars, on our own pages. (Decided: upstream by default; in-stack containers are shipped by cadmus, one per model, with serving software we choose per model in step 1 (a model that does not work on vLLM gets another server); either way the API is OpenAI-compatible.)
5. **How the `mineru` engine talks to MinerU.** (Decided: option (a), `mineru-vl-utils` in `layout-sidecar`, `layout_detect`; the sidecar does the OAuth2 token fetch as for its other profiles and passes it as a Bearer header in `server_headers`, recreating the client when the token expires; `model_name` is set from the profile and `skip_model_name_checking=True` so a LiteLLM proxy without `/models` does not trip it. Option (b) stays the fallback if step 1 finds the gateway rejects the client's extra fields.) Read from `mineru-vl-utils` 2.0.10 source (Apache-2.0; the model server is plain OpenAI-compatible, the library only holds prompts and the output parser):
   - `MinerUClient(backend="http-client", server_url=..., model_name=..., server_headers=...)` connects to an already running server: `POST {server_url}/v1/chat/completions`, `GET /v1/models` (checked at construction unless `skip_model_name_checking=True` with `model_name` set; some gateways do not expose `/models`).
   - **Layout-only call exists:** `layout_detect(image)` = one request, prompt `"\nLayout Detection:"`, image resized to 1036x1036, bboxes returned as 0-1 floats. No per-block pass needed.
   - **Auth: static headers only.** `server_headers` dict (e.g. `Authorization: Bearer ...`) or env `MINERU_VL_API_KEY` (a process-wide env var, overrides any `Authorization` header). The headers are baked into the httpx client at construction: **no OAuth2, no token refresh.** A token that expires needs a new client (the sidecar can build one per request or per token).
   - **Non-standard request fields:** it always sends `skip_special_tokens: false`, `top_k`, `repetition_penalty` and, by default, `vllm_xargs: {no_repeat_ngram_size: 100}` (needs the server to load the library's logits processor `mineru_vl_utils:MinerULogitsProcessor` to have any effect). Strict OpenAI-style gateways may reject the vLLM-specific fields; model names starting `gpt` have some removed. `no_repeat_ngram_size` can be set to `None` in the sampling params to avoid `vllm_xargs`, at the cost of the anti-repeat protection.
   Options: (a) the client in `layout-sidecar` with `layout_detect` (my recommendation: it owns the prompt and parser; dependencies httpx, pillow, pydantic, loguru etc., no torch, no model); (b) reimplement (one prompt plus parsing the layout text and 0-1000 box coordinates; thin, but copies MinerU's format). Step 1 checks it against the real upstream, including whether the gateway accepts the extra fields.
6. **Redaction guard threshold** (Decided: black crops are classified, not dropped: `kind: "redaction"` in `pages.json`, no file, no link; the threshold value is set from real pages in step 7, starting at about 0.95.)

## Implementation order

1. **Spike (no repo changes except the Dockerfile experiment; nothing committed):** on a **throwaway Google Cloud VM per architecture, arm64 and x86_64**, build the **real parser image**
   (`server/Dockerfile`, plain `docker build`, no stack file/venv) with `paddlepaddle` + `paddlex`, the non-headless `opencv-contrib-python` and `libgl1` added. In the running container: does pip resolve, does `import paddlex` work, does the existing parser test suite still pass,
   load `PP-LCNet_x1_0_doc_ori` @ the pinned revision, classify a few rotated pages and one photo, and record the image size growth and the per-page time. Results per architecture go into this plan; delete both VMs
   when done. If it fails on either architecture, pick the next fallback from Design 4. In parallel, serve MinerU, LightOn, PaddleOCR-VL-1.8 and Granite-Docling on vLLM; record MinerU's revision; confirm the empty-prompt request shape works against `ocr-sidecar`'s forwarding
   (OpenAI chat with image only); confirm `mineru-vl-utils` works against the MinerU server (backend, auth headers, layout-only call, boxes equal to `two_step_extract`'s); confirm Granite returns its special tokens through vLLM. Also time MinerU, PaddleOCR-VL and Granite **on CPU** (per page, at the plan's image sizes) to confirm they are usable without a GPU reservation.
2. `ocr-sidecar`: verbatim/empty prompt, `max_tokens`, `X-Truncated`, native-size (no downscale) for the route profile; tests.
3. `layout-sidecar`: `mineru` engine only (client call per step 1, 0-1 box scaling, label map; no local model); tests with a hand-written MinerU block list (one `image`, one `text` block) and a known 0-1 -> pixel scaling; a `granite` profile test on a doctags string
   (the engine exists), plus the `skip_special_tokens` and `max_tokens` checks (Design 6).
3b. **Serving containers (in-stack option):** one container definition per model (LightOn, MinerU, PaddleOCR-VL, Granite-Docling) with the serving software picked in step 1: image build or pinned upstream image, pinned model revision, GPU reservation for LightOn only (the others CPU, per step 1's CPU timings), weights volume, healthcheck, internal network shared with its sidecar; generated into the overlay and deployed only when its setting is on (as the sidecars are). No default-on service.
4. Wrapper and parser: new features `ocr-route`, `ocr-frames`, `layout-image` (wrapper, sidecar instances); `layout.py` picks the feature by route; the router (word count, threshold, failure -> text route); `ocr.py` reduced to prep + remote OCR + orientation + `ocr_page` flow (parallel calls, redaction guard, rotated crops, appended links, notes); `page_ocr.py` (tiers, gate and word coverage removed,
   `plain_image_text` through the remote); `frame_ocr.py`; `parse.py`/`media_markdown.py` callers.
5. Delete Tesseract: code, env, Dockerfile packages, `pytesseract`, tests for it; update `wrapper.py` pass-through, `docker-compose.parse.yml` and `config.env.example` (Design 6).
6. Tests: updated `test_ocr`, `test_page_ocr`, `test_frame_ocr`, `test_sidecar_call`, sidecar tests (above); crop rotation dimensions; either call failing; truncation note; redaction guard (black crop recorded as `kind: redaction` with no file, normal crop kept); router (word count with markup, threshold, route failure, image route has no text and no LightOn call).
7. **Verify by eye** (guide): run 2-3 real pages end to end through the stack and look at the crops and markdown; re-measure on our own pages (the guide's numbers are small-sample), and set the router and redaction thresholds.
8. Docs; move this plan to `docs/implemented-plans/`, update both indexes.

## Files to change

| File | Change |
|---|---|
| `server/cadmus_parser_server/ocr.py` | Tesseract and language machinery removed; prep at 2048; router; `ocr_page` runs OCR and layout in parallel (text route) or Granite boxes only (image route), redaction guard, rotates crops, appends links |
| `server/cadmus_parser_server/page_ocr.py` | tiers, gate, word coverage and the full-page-figure special case removed; `route`/`words` in `pages.json`; `plain_image_text` via remote |
| `server/cadmus_parser_server/frame_ocr.py` | remote only; `conf` dropped |
| `server/cadmus_parser_server/layout.py` | chain chosen by route |
| `server/cadmus_parser_server/parse.py`, `media_markdown.py` | callers of the removed `ocr_engine` / `resolve_langs` |
| `server/cadmus_parser_server/wrapper.py`, `docker-compose.parse.yml` | removed `CADMUS_OCR_*` Tesseract variables; new features `ocr-route`, `ocr-frames`, `layout-image` with their own sidecar instances |
| `config.env.example` | Tesseract variables removed; LightOn, `route` (PaddleOCR-VL) and `frames` OCR profiles, MinerU and Granite layout profiles, `CADMUS_OCR_MAX_SIDE=2048`, default chain, revision pins and licence notes (Design 6) |
| `docker-compose.parse.yml` / overlay generation, new serving image dirs | optional serving containers per model (GPU only for LightOn, pinned revision, weights volume, healthcheck), enabled by setting; sidecars point at them via `base_url` (Design 1) |
| `server/Dockerfile`, `server/pyproject.toml` | no `tesseract-ocr*`, no `pytesseract`; `paddlex` + `paddlepaddle`, `opencv-contrib-python`, `libgl1` and the orientation weights baked in (pinned revision) |
| `ocr-sidecar/app.py` | verbatim empty prompt, `max_tokens`, `X-Truncated` |
| `layout-sidecar/app.py`, its requirements | `mineru` engine (client per open question 5; no local model) |
| `server/tests/`, `ocr-sidecar/tests/`, `layout-sidecar/tests/` | see step 6 |

## Docs to update

`docs/reference.md` (frame-ocr output, figure extraction, page tiers removed, `pages.json` `route`/`words`, the router, removed variables, `options["ocr"]["langs"]` ignored), `docs/processors.md` (`page-ocr`), `docs/parser-image.md` (no Tesseract; the optional in-stack serving containers, their GPU and egress needs; replace the
OCR languages section), `docs/sidecar-protocol.md` (the `mineru` engine, the `granite` profile, the role features, `X-Truncated`, verbatim prompt), `docs/layout-models.md` (MinerU, Granite-Docling, PaddleOCR-VL, the orientation model and where it runs, licences), `docs/CHANGES.md`
(breaking: removed variables and the ignored `langs` option). Each updated section links back with "See also: [Plan: MinerU + LightOn OCR](../implemented-plans/ocr-models.md)".


## Results (spike and check, 2026-12-11)

Spike resources: one e2-standard-8 (x86_64) and one g2-standard-8 with an L4 (asia-southeast1-a: europe-west4 and the other tried zones were out of L4 stock), both deleted afterwards; about 3.5 hours of the GPU VM. arm64 was built and run locally.

**Orientation in the parser image (Design 4): works, in a child process.**
- `paddlepaddle` 3.2.2 + `paddlex` 3.8.0 + non-headless `opencv-contrib-python` + `libgl1`/`libglib2.0-0` resolve and import on Debian bookworm / Python 3.11, on arm64 and x86_64 (no pip conflict beyond the existing `blackboxprotobuf` protobuf warning; numpy 2.4.6 -> 2.3.5). The image grows 3.3 -> 4.3 GB (+0.8 GB with the weights).
- `PP-LCNet_x1_0_doc_ori` @ `d3b95a6d...` loads from a baked-in directory with no network, as an unprivileged uid on a read-only root: 0.03-0.1 s a page after a 1-4 s start (x86_64 4 s, arm64 1 s). The label is the counter-clockwise angle that makes the page upright (a page turned 90 degrees ccw gives `270`), so `crop.rotate(angle)` is right.
- **Found: PaddlePaddle segfaults when onnxruntime was imported earlier in the same process** (markitdown's magika does): the in-process version crashed the whole test suite inside the image. Fix: the classifier runs in its own long-lived child process (`orient_worker`, JSON lines on stdin/stdout, same venv, started on first use, no restart after a failure). The parser test suite then passes in the image on both architectures (the failures that remain also fail in the image without this layer: tests that need the repo layout or host tools).
- The first fallback of the plan (a separate venv) was not needed: only a separate process.

**Serving on vLLM 0.31.0, one L4 (23 GB), through the real sidecars and the real `ocr.ocr_page`:**
- LightOnOCR-3-4B (`b71010f0...`), an image-only message with an empty prompt: works through `ocr-sidecar`. 3-4 s on pages with little text, 27-62 s on full text pages. 8.6 GB weights; needs `--max-model-len 8192 --max-num-seqs 16` at `--gpu-memory-utilization 0.62` (the default 256 sequences did not fit with MinerU beside it). LightOn also emits HTML tables and `![image](image_N.png)` placeholders pointing at nothing: the parser strips the placeholders.
- MinerU2.5-Pro (revision `d3f5e08d...`, Apache-2.0): works through `mineru-vl-utils` 2.0.10 `MinerUClient(backend="http-client", ...).layout_detect` against the vLLM server, with the sidecar's own `server_headers`, `skip_model_name_checking=True` and the `/v1` suffix stripped from `server_url`. 4-9 s a page. The library's `MinerULogitsProcessor` is **not usable** with vLLM 0.31 (it refuses the class), so it is not passed: the `no_repeat_ngram_size` protection is absent (no runaway seen on 8 pages). Boxes looked right on the pages inspected (a stamp, a photographed bank statement).
- PaddleOCR-VL-1.8 (`104b2c07...`) as the router read, prompt `OCR:`, native size: ~3.5 s a page. Word counts: text pages 97-195, image pages 1-14 (scene text 4-14); the default `router_min_words` 20 splits them correctly on this sample. A framed photo of two documents read as 1 word, an image page, as designed.
- granite-docling-258M (`cfc93c2f...`): ~2 s a page. **Its answers are `<doc>...</doc>` or `<ocr>...</ocr>`, not `<doctag>`: the old check raised "no doctags" on every page without regions; fixed** (and tested). It returned a whole-page box for the framed photo and no box for pure scene photos.
- Both `--logits-processors` and the FlashInfer sampler failed in this setup (FlashInfer needs a CUDA toolkit to JIT; `VLLM_USE_FLASHINFER_SAMPLER=0`). Python headers and `ninja` on PATH were needed for a pip-installed vLLM; the official image has them.
- The text route ran LightOn and MinerU in parallel with both on one L4 (18.3 GB used). With the OCR sidecar down the page came back with `ocr_failed` and the layout result, as designed. **All four models do not fit one 24 GB GPU together**; the pairs lighton + mineru and mineru + route + granite do.
- **CPU**: MinerU on 8 vCPUs (transformers, bf16) took 122-125 s a page: too slow, so every model gets a GPU reservation in the in-stack serving (Design 1 had CPU for the three small ones); Granite and PaddleOCR-VL on CPU were not measured.

**In-stack serving (3b):** `vllm/vllm-openai:v0.31.0` at the pinned revisions, Docker + NVIDIA toolkit (`default-runtime: nvidia`), `/health` healthcheck: LightOn and MinerU containers both came up healthy and fit together (18.3 GB). The weights download needs egress. **vLLM profiles memory at start: two containers starting together disturb each other** (MinerU started during LightOn's 3-minute profile and LightOn failed with "no available memory for the cache blocks"); started one after the other they work; in a stack the failed one is restarted by `restart_policy: any`. Not run: a real `docker stack deploy` of the overlay (the stack was checked as generated YAML and the same image and arguments with `docker run`).

**Thresholds (step 7):** `router_min_words` stays 20 (8 pages: no text page below 97 words, no image page above 14). `max_black_frac` stays 0.95: none of the sampled pages had a box that was one black rectangle (the redacted pages' black bars are small parts of larger crops), so the redaction guard was only checked on a synthetic black crop.

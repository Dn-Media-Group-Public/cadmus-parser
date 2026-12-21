# How to build the parser image

The parser service (the wrapper, not your service) runs in its own image. It needs no base image from this library: add the library source and run its installer, on any Debian/Ubuntu base with `python3`. `install.sh` sets up what the wrapper needs at runtime: `tini`, `util-linux` (`setpriv`), the `wrapper` uid 900 with `/scratch`, and a venv with the server installed.

```dockerfile
FROM debian:bookworm-slim
ENV PATH=/venv/bin:$PATH
ADD lib/cadmus-parser /cadmus
RUN apt-get update && apt-get install -y --no-install-recommends unar libmagic1 libimage-exiftool-perl ffmpeg flac && rm -rf /var/lib/apt/lists/* \
 && /cadmus/server/install.sh s3,files            # tini, util-linux, the `wrapper` uid, /scratch, a venv /venv, pip install of the server with these extras
COPY toy/ /src/toy/
RUN pip install --no-cache-dir /src/toy           # a processor package of your own (or only the default ones, from the `files` extra)
RUN pip install --no-cache-dir "/cadmus/server[gcs]" && chmod -R a+rX /venv     # GCS support, AFTER the processors (see below)
VOLUME /scratch
EXPOSE 8080
ENTRYPOINT ["tini", "--", "/cadmus/server/entrypoint.sh"]
```

- `media-decode` (in `files`) needs `ffmpeg` with libx264 and libopus (Debian's has both) and installs `pillow-heif` (HEIC; a wheel that bundles libheif).
  See also: [Plan: media decode](implemented-plans/02-media-decode.md)
- The system tools of the default processors: `unar` (rar and other archives), `exiftool`, `ffmpeg`/`ffprobe`, `libmagic1` (file type detection through `python-magic`, with its magic database), `flac` (markitdown's audio converter) `server/Dockerfile` installs all of them; a missing tool degrades silently to a note in `status.json`.
- `install.sh [extras]` takes the server's extras (`s3` default, `files` = the default processors, `gcs`); the source stays in `/cadmus` for later `pip install`s.
- Install GCS support **after** the processors: `blackboxprotobuf` (used by `files`) pins a protobuf that `gcsfs` refuses, and pip then only warns.
- The venv must stay world-readable (`chmod -R a+rX /venv`): the parser runs as a pool uid, not as the wrapper's uid.
- Scratch keeps every intermediate until the job ends: size `CADMUS_PARSE_SCRATCH` for the input plus the kept intermediates of the largest job (the per-job limits still bound it).
  See also: [Plan: processor handoff](implemented-plans/01-processor-handoff.md)
- `/scratch` is an anonymous volume: the scratch area is ephemeral, so a restart deletes what a crash left.
- The `layout-sidecar` image takes the model weights as build arguments (`MODEL_URL`, `MODEL_SHA256`, `MODEL_NAME`, `MODEL_LICENSE`): fetched in a build stage, checked, recorded in a label and `/models/README`; `model_path` in a profile names the file. A different model is a different image tag.
- Sidecars are used as built by the library: `docker build -f blob-sidecar/Dockerfile .`, `docker build -f ocr-sidecar/Dockerfile .`, `docker build -f asr-sidecar/Dockerfile .` (the library root is the context). `server/Dockerfile`
  builds a ready-made image with the default processors and their tools (the quickstart uses it).
- Point the stack at your image with the overlay: `CADMUS_PARSER_IMAGE=myorg/my-parser:1 python -m cadmus_parser_server.overlay`.

## OCR and languages

The parser image holds no OCR engine and no model: text, figure boxes and the page-routing read are remote (the `ocr`, `ocr-route`, `layout` and `layout-image` sidecars, docs/reference.md#figure-extraction), and the models detect the
language themselves, so there is nothing to install and `options["ocr"]["langs"]` is ignored. Page orientation uses `PP-LCNet_x1_0_doc_ori` (PaddleX, CPU, about 0.05-1 s a page after a few seconds of start): `server/Dockerfile` installs `paddlepaddle` 3.2.2, `paddlex` 3.8.0, the **non-headless** `opencv-contrib-python`
and `libgl1`/`libglib2.0-0`, and bakes the weights (revision `d3b95a6dff5fe8a94f2748e12b61cb26818a0df8`) into `/models`: the parser has no egress and downloads nothing. It runs in a **child process** of the parser (`cadmus_parser_server.orient_worker`,
started on first use, one per parser process): PaddlePaddle segfaults when onnxruntime (imported by markitdown's file type detection) was loaded earlier in the same process. An image without `/models/PP-LCNet_x1_0_doc_ori` simply
does not rotate crops; a failure of the worker is a note and no rotation, and the worker is not restarted in that process. Cost: about 0.8 GB more image (4.3 GB against 3.3 GB on arm64, same on x86_64).
**Serving the models yourself** (optional): `CADMUS_SERVE_LIGHTON`, `CADMUS_SERVE_MINERU`, `CADMUS_SERVE_ROUTE`, `CADMUS_SERVE_GRANITE` = 1 make the overlay add `serve-<name>` vLLM containers (`vllm/vllm-openai:v0.31.0`, model revisions pinned, weights in the `cadmus-models` volume, `/health` healthcheck, a network shared with the ocr and layout sidecars only). They need a GPU node (NVIDIA runtime as `default-runtime`, `CADMUS_SERVE_PLACEMENT`), egress for the first weight download, and are never on by default. One 24 GB L4 fits lighton + mineru, or mineru + route + granite; start them one after the other (vLLM profiles memory at start). What was measured: `docs/implemented-plans/ocr-models.md`.
See also: [Plan: Figure extraction](implemented-plans/figure-extraction.md), [Plan: MinerU + LightOn OCR](implemented-plans/ocr-models.md)

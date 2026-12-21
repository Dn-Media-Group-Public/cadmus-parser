# A ready-made parser image (wrapper plus the default processors and every tool they use: unar, exiftool, ffmpeg, flac, libmagic): enough to try cadmus, or to run as is. For your own processors
# or tools build your own: docs/parser-image.md. Build context: the repo root (docker build -f server/Dockerfile -t cadmus-parser:local .).
FROM debian:bookworm-slim
ENV PATH=/venv/bin:$PATH
ADD . /cadmus
RUN apt-get update \
 && apt-get install -y --no-install-recommends unar libmagic1 libimage-exiftool-perl ffmpeg flac \
 && rm -rf /var/lib/apt/lists/* \
 && /cadmus/server/install.sh s3,files
# GCS support after the processors: blackboxprotobuf pins a protobuf that gcsfs refuses (pip only warns)
RUN pip install --no-cache-dir "/cadmus/server[gcs]" && chmod -R a+rX /venv
# page orientation (docs/implemented-plans/ocr-models.md, step 1: proven on arm64 and x86_64): PaddleX needs the NON-headless opencv-contrib-python and libgl1/libglib2.0-0; the weights are
# baked in at a pinned revision (the parser has no egress), cadmus_parser_server.ocr loads them from /models. Without this layer crops keep the page's orientation.
RUN apt-get update && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir paddlepaddle==3.2.2 paddlex==3.8.0 opencv-contrib-python \
 && python -c "from huggingface_hub import snapshot_download as d; d('PaddlePaddle/PP-LCNet_x1_0_doc_ori', revision='d3b95a6dff5fe8a94f2748e12b61cb26818a0df8', local_dir='/models/PP-LCNet_x1_0_doc_ori')" \
 && rm -rf /models/PP-LCNet_x1_0_doc_ori/.cache && chmod -R a+rX /venv /models
# the scratch area is ephemeral: an anonymous volume of the task (never a named one), so a restart deletes what a crash left
VOLUME /scratch
EXPOSE 8080
ENTRYPOINT ["tini", "--", "/cadmus/server/entrypoint.sh"]

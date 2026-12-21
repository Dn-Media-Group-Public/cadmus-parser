# Layout models: candidates, sizes, licences

Survey of layout-detection models considered for the `layout-sidecar` default (see [the plan](plans/layout-defaults-in-cadmus.md)).
Sources: the Hugging Face model cards and file trees, read in November 2026. Sizes are the model file(s) as listed on the repo; licences are what the cards declare.

| Model | Size | License | Code change in `app.py`? |
|---|---|---|---|
| DocLayout-YOLO, original `.pt` (the model the first plan assumed) | 41 MB | Apache-2.0 weights, AGPL-3.0 code | No (but needs our own ONNX export) |
| DocLayout-YOLO ONNX, [wybxc](https://huggingface.co/wybxc/DocLayout-YOLO-DocStructBench-onnx) | 75 MB | Apache-2.0 | No |
| DocLayout-YOLO ONNX, [anyformat](https://huggingface.co/anyformat/doclayout-yolo-docstructbench) | 76 MB | Apache-2.0 | No |
| DocLayout-YOLO ONNX, [podongchip](https://huggingface.co/podongchip/DocLayout-YOLO-DocStructBench-ONNX) | 77 MB | Apache-2.0 | No |
| docling-layout-heron (RT-DETR v2), [ONNX mirror](https://huggingface.co/xberg-io/layout-models) | 169 MB | Apache-2.0 | Yes |
| PP-DocLayout-S, [ONNX](https://huggingface.co/stefanj0/PP-DocLayout-S-ONNX) | 5 MB | Apache-2.0 | Yes |
| PP-DocLayout-M, [Paddle only](https://huggingface.co/PaddlePaddle/PP-DocLayout-M) | 24 MB | Apache-2.0 | Yes |
| PP-DocLayout-L, [Paddle only](https://huggingface.co/PaddlePaddle/PP-DocLayout-L) | 130 MB | Apache-2.0 | Yes |
| PP-DocLayout_plus-L, [Paddle only](https://huggingface.co/PaddlePaddle/PP-DocLayout_plus-L) | 130 MB | Apache-2.0 | Yes |
| PP-DocLayoutV3, [ONNX](https://huggingface.co/phungpx/PP-DocLayoutV3-ONNX) | 134 MB | Apache-2.0 | Yes |
| YOLO11n DocLayNet, [avbiswas](https://huggingface.co/avbiswas/yolo11n-doclaynet) (`.pt`) | 5.6 MB | AGPL-3.0 | No |
| YOLOv10m DocLayNet, [Oblix](https://huggingface.co/Oblix/yolov10m-doclaynet_ONNX_document-layout-analysis) (ONNX) | 62 MB | no licence tag shown (card not fetched) | No |

## Models of the OCR pipeline

See also: [Plan: MinerU + LightOn OCR](implemented-plans/ocr-models.md). All reached over an OpenAI-compatible API (upstream or served by the operator); licences are the guide's statement (Apache-2.0 for all), to be re-checked on each model card when a revision is pinned.

| Model | Role | Where it runs | Pin |
|---|---|---|---|
| `opendatalab/MinerU2.5-Pro-2604-1.2B` | figure boxes of text pages (`layout`, engine `mineru`) | remote (1.2 B, ~2.3 GB) | `d3f5e08d073c21466bbabe21c71bb1e9c2e595da` (the guide recorded none; this is the one run in the spike) |
| `lightonai/LightOnOCR-3-4B` | page text (`ocr`) | remote, needs a GPU (~9 GB bf16) | `b71010f095dc3735de7ee6b9969bff8f8f50b39a` |
| `PaddlePaddle/PaddleOCR-VL-1.8` | the router read (`ocr-route`) | remote | `104b2c073daf3dd0fa96d2f1eca46c5002f0e6f5` |
| `ibm-granite/granite-docling-258M` | figure boxes of image pages (`layout-image`, `openai-vlm` + doctags) | remote | `cfc93c2fafd4b19bc7ea2f4206d4579d0ab9de6a` |
| `PaddlePaddle/PP-LCNet_x1_0_doc_ori` | page orientation (crops are rotated upright) | in the parser image, CPU, in a child process (it segfaults beside onnxruntime) | `d3b95a6dff5fe8a94f2748e12b61cb26818a0df8` |

Measured on one L4 with vLLM 0.31.0 (8 real pages): LightOn 3-60 s a page, MinerU 4-9 s, PaddleOCR-VL ~3.5 s, Granite ~2 s; MinerU on 8 vCPUs ~120 s. Licences read from the model cards: Apache-2.0 for all four. The guide's numbers (box F1 0.56 against Chandra's 0.73, pixel IoU 0.81, mostly small figures; router IoU 0.874) come from `transformers` on 23 pages and are not re-measured on this stack.

## Notes

- **"Paddle only"**: the repo ships PaddlePaddle's native inference format (`inference.pdiparams`, `inference.json`, `inference.yml`), no ONNX. It needs a `paddle2onnx` conversion first (Paddle2ONNX and paddlepaddle are Apache-2.0).
- **"Code change"**: "No" for the YOLO rows rests on `app.py`'s `run_yolo` / `yolo_boxes` handling YOLO output shapes. "Yes" for the RT-DETR and PicoDet rows is a reading of their I/O formats (resize + mean/std normalisation, `im_shape` / `scale_factor` inputs, different output layout); not tried. None of the models was run.
- **DocLayout-YOLO licence**: the official weights card says Apache-2.0, the official code repo (opendatalab/DocLayout-YOLO) is AGPL-3.0, and no card addresses whether the weights count as derived from the code. The ONNX exports only copy the upstream tag. The model is exported at `imgsz=1024`; the `yolo-onnx` default `input_size` is 640.
- **Sizes** are source or export files as listed, not measured container sizes. DocLayout-YOLO ONNX is larger than its 41 MB `.pt`.
- **No licence split** is stated on any card (weights vs code), except podongchip's, which notes the `doclayout_yolo` Python package is AGPL-3.0.
- [xberg-io/layout-models](https://huggingface.co/xberg-io/layout-models) also holds a 29 MB MIT table-structure model (TATR); table-only, not page layout.
- The PP-DocLayout-M repo size is the sum of its files (23.8 MB); M / L / plus-L / V3 cards are Apache-2.0 front matter only.

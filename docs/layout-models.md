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

## Notes

- **"Paddle only"**: the repo ships PaddlePaddle's native inference format (`inference.pdiparams`, `inference.json`, `inference.yml`), no ONNX. It needs a `paddle2onnx` conversion first (Paddle2ONNX and paddlepaddle are Apache-2.0).
- **"Code change"**: "No" for the YOLO rows rests on `app.py`'s `run_yolo` / `yolo_boxes` handling YOLO output shapes. "Yes" for the RT-DETR and PicoDet rows is a reading of their I/O formats (resize + mean/std normalisation, `im_shape` / `scale_factor` inputs, different output layout); not tried. None of the models was run.
- **DocLayout-YOLO licence**: the official weights card says Apache-2.0, the official code repo (opendatalab/DocLayout-YOLO) is AGPL-3.0, and no card addresses whether the weights count as derived from the code. The ONNX exports only copy the upstream tag. The model is exported at `imgsz=1024`; the `yolo-onnx` default `input_size` is 640.
- **Sizes** are source or export files as listed, not measured container sizes. DocLayout-YOLO ONNX is larger than its 41 MB `.pt`.
- **No licence split** is stated on any card (weights vs code), except podongchip's, which notes the `doclayout_yolo` Python package is AGPL-3.0.
- [xberg-io/layout-models](https://huggingface.co/xberg-io/layout-models) also holds a 29 MB MIT table-structure model (TATR); table-only, not page layout.
- The PP-DocLayout-M repo size is the sum of its files (23.8 MB); M / L / plus-L / V3 cards are Apache-2.0 front matter only.

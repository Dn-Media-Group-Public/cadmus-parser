"""The page-orientation classifier in a process of its own (docs/implemented-plans/ocr-models.md, step 1): PaddlePaddle segfaults when onnxruntime (markitdown's magika) was imported
earlier in the same process, so `ocr.orientation` talks to this one. Protocol on stdin/stdout, one JSON line each: {"path": "<png>"} -> {"angle": 0|90|180|270, "score": 0..1}
(angle = degrees to rotate counter-clockwise to make the page upright). argv[1] = the model directory. Never imports onnxruntime or markitdown."""

import json
import os
import sys


def main() -> None:
    out = os.fdopen(os.dup(1), "w")  # paddle may print on stdout: keep the protocol on a private copy of it
    os.dup2(2, 1)
    import numpy as np
    from paddlex import create_model
    from PIL import Image

    model = create_model("PP-LCNet_x1_0_doc_ori", model_dir=sys.argv[1])
    print(json.dumps({"ready": True}), file=out, flush=True)
    for line in sys.stdin:
        with Image.open(json.loads(line)["path"]) as im:
            r = next(iter(model.predict(np.array(im.convert("RGB")), batch_size=1)))
        print(json.dumps({"angle": int(r["label_names"][0]), "score": float(r["scores"][0])}), file=out, flush=True)


if __name__ == "__main__":
    main()

# Plans

Unimplemented feature plans. Each is a draft until the maintainers agree it; "Open questions" lists what still needs a decision.
They were written for the article-graph consumer (its `docs/plans/cadmus-parsing.md`, which depends on all of them) but are written as general cadmus features.

Implementation order: `processor-handoff` (done: [implemented](../implemented-plans/01-processor-handoff.md)) then `media-decode` (done: [implemented](../implemented-plans/02-media-decode.md)), and `sidecar-usage-reporting` (done: [implemented](../implemented-plans/03-sidecar-usage-reporting.md)), and `asr` (done: [implemented](../implemented-plans/04-asr.md)), and `caption` (done: [implemented](../implemented-plans/05-caption.md)), and `frame-ocr` (done: [implemented](../implemented-plans/06-frame-ocr.md)), and `filetype-detection` (done: [implemented](../implemented-plans/07-filetype-detection.md)), and `image-text-only-ocr` (done: [implemented](../implemented-plans/image-text-only-ocr.md)).

`figure-extraction` is done: [implemented](../implemented-plans/figure-extraction.md). `thin-sidecars` is done: [implemented](../implemented-plans/thin-sidecars.md). The `oauth2-upstream-auth` plan is done: [implemented](../implemented-plans/oauth2-upstream-auth.md). `page-images` is done: [implemented](../implemented-plans/page-images.md).

- [media-markdown](media-markdown.md) — combined time-interleaved `parsed/<path>.md` for images, video and audio from ASR, captions and frame OCR
- [skip-already-ocred-pages](skip-already-ocred-pages.md) — no re-OCR of PDF pages that already carry a hidden OCR text layer (profile setting `reocr` to force it)

"""The stack file overlay, built from the environment alone: `python -m cadmus_parser_server.overlay > parse-overlay.yml`, deployed after docker-compose.parse.yml
(`docker stack deploy -c docker-compose.parse.yml -c yours.yml -c parse-overlay.yml ...`, the overlay last). It takes no arguments; every CADMUS_* variable is documented in config.env.example.

It adds: a sidecar (with its image, network and generated tables) for every feature whose CADMUS_<F>_PROFILES is set, the networks of CADMUS_NETWORKS
(internal, with the parser on them), the dev store's network for the egress proxy (CADMUS_DEV_STORE), and your image for `parser` (CADMUS_PARSER_IMAGE).

Sidecar tokens are derived, not configured: HMAC-SHA256(CADMUS_WRAPPER_TOKEN, "<feature>:<profile>"), put into the sidecar's profile table and into the
parser's generated CADMUS_<F>_TABLE. The output therefore contains secrets: create the file with restrictive permissions, never commit or log it.
The output is JSON, which is YAML, with every `$` doubled (`docker stack deploy` interpolates `$` in every file)."""

import hashlib
import hmac
import json
import os
import sys
from collections.abc import Mapping

# feature -> (default timeout, default max body[, default max concurrent]): only the layout sidecar runs local compute and caps it
# `ocr-route` / `ocr-frames` and `layout-image` are further instances of the ocr and layout sidecars (same image and code, own profiles, network and tokens: docs/implemented-plans/ocr-models.md)
SIDECARS = {"ocr": (120, 10485760), "ocr-route": (120, 10485760), "ocr-frames": (120, 10485760), "asr": (600, 26214400), "caption": (120, 33554432), "layout": (120, 10485760, 2),
            "layout-image": (120, 10485760, 2)}
FALLBACKS = {"asr": "ASR_FALLBACK", "caption": "CAPTION_FALLBACK"}  # the fallback model is served by the same sidecar: its table is generated from the same profiles


# The optional serving containers (docs/implemented-plans/ocr-models.md, 3b): CADMUS_SERVE_<NAME>=1 adds `serve-<name>`, a vLLM OpenAI-compatible server (the version the spike was run with) at a pinned model
# revision, reached by a profile with "base_url": "http://serve-<name>:8000/v1", "auth": "none". name -> (model, revision, vLLM arguments). The GPU fractions fit lighton + mineru, or mineru + route +
# granite, on one 24 GB L4 (what was measured). vLLM sizes its memory by profiling: two containers starting at the same moment disturb each other's profile (one fails and the stack's
# `restart_policy: any` restarts it, which then works); the FlashInfer sampler is off because it needs a CUDA toolkit to build; CADMUS_SERVE_<NAME>_ARGS appends arguments (a later flag wins). Every model needs a GPU: MinerU measured ~120 s a page on 8 vCPUs.
SERVE_IMAGE = "vllm/vllm-openai:v0.31.0"
SERVE = {"lighton": ("lightonai/LightOnOCR-3-4B", "b71010f095dc3735de7ee6b9969bff8f8f50b39a", ["--max-model-len", "8192", "--max-num-seqs", "16", "--gpu-memory-utilization", "0.62", "--limit-mm-per-prompt", '{"image":1}']),
         "mineru": ("opendatalab/MinerU2.5-Pro-2604-1.2B", "d3f5e08d073c21466bbabe21c71bb1e9c2e595da", ["--max-model-len", "8192", "--gpu-memory-utilization", "0.3", "--limit-mm-per-prompt", '{"image":1}']),
         "route": ("PaddlePaddle/PaddleOCR-VL-1.8", "104b2c073daf3dd0fa96d2f1eca46c5002f0e6f5", ["--max-model-len", "8192", "--gpu-memory-utilization", "0.3", "--limit-mm-per-prompt", '{"image":1}']),
         "granite": ("ibm-granite/granite-docling-258M", "cfc93c2fafd4b19bc7ea2f4206d4579d0ab9de6a", ["--max-model-len", "8192", "--gpu-memory-utilization", "0.2"])}


def derive(key: str, feature: str, profile: str) -> str:
    """The token of a sidecar profile (`profile` = "admin" for the usage-reporting token), the same on both sides without being stored anywhere."""
    return hmac.new(key.encode(), f"{feature}:{profile}".encode(), hashlib.sha256).hexdigest()


def overlay(environ: Mapping[str, str]) -> dict:
    e = environ
    nets = e.get("CADMUS_NETWORKS", "").replace(",", " ").split()
    parser: dict = {"networks": nets}
    if e.get("CADMUS_PARSER_IMAGE"):
        parser["image"] = e["CADMUS_PARSER_IMAGE"]
    doc: dict = {"version": "3.8", "services": {"parser": parser}, "networks": {n: {"driver": "overlay", "internal": True} for n in nets}}
    if dev := e.get("CADMUS_DEV_STORE"):
        allow = f"{e.get('CADMUS_PROXY_ALLOW', '')} {dev}".strip()
        doc["services"]["blob-sidecar"] = {"networks": [e.get("CADMUS_DEV_STORE_NETWORK") or dev.split(":")[0]], "environment": {"CADMUS_PROXY_ALLOW": allow}}
    for feature, (timeout, max_body, *concurrent) in SIDECARS.items():
        F, base = feature.upper().replace("-", "_"), feature.split("-")[0]  # F: the operator's variable names; base: the sidecar kind (its image and the variables its code reads)
        B = base.upper()
        if not (raw := e.get(f"CADMUS_{F}_PROFILES", "").strip()):
            continue
        key = e.get("CADMUS_WRAPPER_TOKEN")
        if not key:
            raise SystemExit(f"CADMUS_{F}_PROFILES is set: CADMUS_WRAPPER_TOKEN (the key the sidecar tokens are derived from) must be set too")
        profiles = json.loads(raw)
        if not isinstance(profiles, dict) or not all(isinstance(p, dict) for p in profiles.values()):
            raise SystemExit(f"CADMUS_{F}_PROFILES must be a JSON object of profile objects")
        if bad := sorted(n for n, p in profiles.items() if "token" in p):
            raise SystemExit(f"CADMUS_{F}_PROFILES: profile(s) {', '.join(bad)} set `token`; it is derived from CADMUS_WRAPPER_TOKEN, remove it")
        admin = derive(key, feature, "admin")
        url = f"http://{feature}-sidecar:8080"
        table = {n: {"url": url, "token": derive(key, feature, n), "admin_token": admin, **({"reocr": True} if feature == "ocr" and p.get("reocr") else {})}
                 for n, p in profiles.items()}  # reocr is read by the parser, not the sidecar
        parser.setdefault("environment", {})[f"CADMUS_{F}_TABLE"] = json.dumps(table)
        if feature in FALLBACKS:
            parser["environment"][f"CADMUS_{FALLBACKS[feature]}_TABLE"] = json.dumps(table)
        prefix = e.get("CADMUS_IMAGE_PREFIX", "")
        doc["services"][f"{feature}-sidecar"] = {
            "image": f"{prefix}cadmus-parser-{base}-sidecar:{e.get('CADMUS_IMAGE_TAG') or 'local'}", "cap_drop": ["ALL"],
            "cap_add": ["NET_ADMIN", "SETUID", "SETGID", "SETPCAP", "KILL"], "deploy": {"replicas": 1, "restart_policy": {"condition": "any"}},
            "environment": {f"CADMUS_{B}_PROFILES": json.dumps({n: {**p, "token": derive(key, feature, n)} for n, p in profiles.items()}),
                            f"CADMUS_{B}_ADMIN_TOKEN": admin, f"CADMUS_{B}_TIMEOUT": e.get(f"CADMUS_{F}_TIMEOUT") or str(timeout),
                            f"CADMUS_{B}_MAX_BODY": e.get(f"CADMUS_{F}_MAX_BODY") or str(max_body),
                            **({f"CADMUS_{B}_MAX_CONCURRENT": e.get(f"CADMUS_{F}_MAX_CONCURRENT") or str(concurrent[0])} if concurrent else {})},
            "networks": [f"parse-{feature}", "public"]}
    serving = [n for n in SERVE if e.get(f"CADMUS_SERVE_{n.upper()}") == "1"]
    for n in serving:
        model, rev, args = SERVE[n]
        svc: dict = {"image": e.get("CADMUS_SERVE_IMAGE") or SERVE_IMAGE, "command": [model, "--revision", rev, "--port", "8000", *args, *e.get(f"CADMUS_SERVE_{n.upper()}_ARGS", "").split()],
                     "environment": {"HF_HOME": "/models", "VLLM_USE_FLASHINFER_SAMPLER": "0", "NVIDIA_VISIBLE_DEVICES": "all", "NVIDIA_DRIVER_CAPABILITIES": "compute,utility"},  # needs `default-runtime: nvidia` in the node's daemon.json
                     "volumes": ["cadmus-models:/models"], "networks": ["serve", "public"],  # public: the way out for the weights (the sidecars never see it)
                     "healthcheck": {"test": ["CMD", "curl", "-sf", "http://localhost:8000/health"], "interval": "30s", "timeout": "5s", "retries": 5, "start_period": "900s"},
                     "deploy": {"replicas": 1, "restart_policy": {"condition": "any"}, **({"placement": {"constraints": [e["CADMUS_SERVE_PLACEMENT"]]}} if e.get("CADMUS_SERVE_PLACEMENT") else {})}}
        doc["services"][f"serve-{n}"] = svc
    if serving:
        doc["networks"]["serve"] = {"driver": "overlay", "internal": True}  # sidecars <-> serving containers
        doc["volumes"] = {"cadmus-models": {}}
        for name, svc in doc["services"].items():
            if name.endswith("-sidecar") and name.split("-sidecar")[0].split("-")[0] in ("ocr", "layout"):
                svc["networks"].append("serve")
    return doc


def main() -> None:
    if len(sys.argv) > 1:
        raise SystemExit("takes no arguments: configure with CADMUS_* environment variables (config.env.example)")
    print(json.dumps(overlay(os.environ), indent=2).replace("$", "$$"))  # `docker stack deploy` interpolates $ in every file: $$ is a literal $


if __name__ == "__main__":
    main()

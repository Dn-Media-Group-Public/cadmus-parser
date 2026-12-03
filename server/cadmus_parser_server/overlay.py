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
SIDECARS = {"ocr": (120, 10485760), "asr": (600, 26214400), "caption": (120, 33554432), "layout": (120, 10485760, 2)}
FALLBACKS = {"asr": "ASR_FALLBACK", "caption": "CAPTION_FALLBACK"}  # the fallback model is served by the same sidecar: its table is generated from the same profiles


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
        F = feature.upper()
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
        table = {n: {"url": url, "token": derive(key, feature, n), "admin_token": admin} for n in profiles}
        parser.setdefault("environment", {})[f"CADMUS_{F}_TABLE"] = json.dumps(table)
        if feature in FALLBACKS:
            parser["environment"][f"CADMUS_{FALLBACKS[feature]}_TABLE"] = json.dumps(table)
        prefix = e.get("CADMUS_IMAGE_PREFIX", "")
        doc["services"][f"{feature}-sidecar"] = {
            "image": f"{prefix}cadmus-parser-{feature}-sidecar:{e.get('CADMUS_IMAGE_TAG') or 'local'}", "cap_drop": ["ALL"],
            "cap_add": ["NET_ADMIN", "SETUID", "SETGID", "SETPCAP", "KILL"], "deploy": {"replicas": 1, "restart_policy": {"condition": "any"}},
            "environment": {f"CADMUS_{F}_PROFILES": json.dumps({n: {**p, "token": derive(key, feature, n)} for n, p in profiles.items()}),
                            f"CADMUS_{F}_ADMIN_TOKEN": admin, f"CADMUS_{F}_TIMEOUT": e.get(f"CADMUS_{F}_TIMEOUT") or str(timeout),
                            f"CADMUS_{F}_MAX_BODY": e.get(f"CADMUS_{F}_MAX_BODY") or str(max_body),
                            **({f"CADMUS_{F}_MAX_CONCURRENT": e.get(f"CADMUS_{F}_MAX_CONCURRENT") or str(concurrent[0])} if concurrent else {})},
            "networks": [f"parse-{feature}", "public"]}
    return doc


def main() -> None:
    if len(sys.argv) > 1:
        raise SystemExit("takes no arguments: configure with CADMUS_* environment variables (config.env.example)")
    print(json.dumps(overlay(os.environ), indent=2).replace("$", "$$"))  # `docker stack deploy` interpolates $ in every file: $$ is a literal $


if __name__ == "__main__":
    main()

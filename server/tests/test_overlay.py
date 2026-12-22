"""The overlay generator and the static stack file."""

import json
import re
import os

import pytest
import yaml

from cadmus_parser_server import overlay

STACK = os.path.join(os.path.dirname(__file__), "..", "..", "docker-compose.parse.yml")


BASE = {"CADMUS_WRAPPER_TOKEN": "w-secret"}
PROFILES = '{"fast": {"base_url": "http://up", "model": "m"}, "slow": {"base_url": "http://up2", "model": "m2"}}'


def test_networks_dev_store_and_parser_image():
    doc = overlay.overlay({"CADMUS_NETWORKS": "a-parse,b-parse", "CADMUS_DEV_STORE": "seaweedfs:8333", "CADMUS_PROXY_ALLOW": "x:1", "CADMUS_PARSER_IMAGE": "me/parser:1"})
    assert doc["services"]["parser"] == {"networks": ["a-parse", "b-parse"], "image": "me/parser:1"}
    assert doc["networks"] == {n: {"driver": "overlay", "internal": True} for n in ("a-parse", "b-parse")}  # isolation: defined by the library, internal
    assert doc["services"]["blob-sidecar"] == {"networks": ["seaweedfs"], "environment": {"CADMUS_PROXY_ALLOW": "x:1 seaweedfs:8333"}}
    assert overlay.overlay({"CADMUS_DEV_STORE": "s:1", "CADMUS_DEV_STORE_NETWORK": "n"})["services"]["blob-sidecar"]["networks"] == ["n"]
    plain = overlay.overlay({})
    assert set(plain["services"]) == {"parser"} and "image" not in plain["services"]["parser"] and plain["networks"] == {}


def test_sidecar_only_when_profiles_set_and_tokens_are_derived_on_both_sides():
    assert set(overlay.overlay(BASE)["services"]) == {"parser"}
    doc = overlay.overlay({**BASE, "CADMUS_OCR_PROFILES": PROFILES, "CADMUS_ASR_PROFILES": PROFILES, "CADMUS_CAPTION_PROFILES": PROFILES, "CADMUS_LAYOUT_PROFILES": PROFILES,
                           "CADMUS_IMAGE_PREFIX": "reg/", "CADMUS_IMAGE_TAG": "7"})
    assert set(doc["services"]) == {"parser", "ocr-sidecar", "asr-sidecar", "caption-sidecar", "layout-sidecar"}
    parser_env = doc["services"]["parser"]["environment"]
    for f in ("ocr", "asr", "caption", "layout"):
        sc, F = doc["services"][f"{f}-sidecar"], f.upper()
        assert sc["networks"] == [f"parse-{f}", "public"] and "NET_ADMIN" in sc["cap_add"] and sc["image"] == f"reg/cadmus-parser-{f}-sidecar:7"
        profiles = json.loads(sc["environment"][f"CADMUS_{F}_PROFILES"])
        table = json.loads(parser_env[f"CADMUS_{F}_TABLE"])
        assert set(table) == {"fast", "slow"} and all(t["url"] == f"http://{f}-sidecar:8080" for t in table.values())
        assert all(profiles[n]["token"] == table[n]["token"] == overlay.derive("w-secret", f, n) for n in table)  # the same token on both sides
        assert sc["environment"][f"CADMUS_{F}_ADMIN_TOKEN"] == table["fast"]["admin_token"] == overlay.derive("w-secret", f, "admin")
        assert profiles["fast"]["base_url"] == "http://up"
    assert len({overlay.derive("w-secret", "ocr", n) for n in ("fast", "slow", "admin")}) == 3 and overlay.derive("other", "ocr", "fast") != overlay.derive("w-secret", "ocr", "fast")
    assert parser_env["CADMUS_ASR_FALLBACK_TABLE"] == parser_env["CADMUS_ASR_TABLE"] and parser_env["CADMUS_CAPTION_FALLBACK_TABLE"] == parser_env["CADMUS_CAPTION_TABLE"]


def test_role_sidecars_are_instances_of_the_base_sidecar():
    doc = overlay.overlay({**BASE, "CADMUS_OCR_ROUTE_PROFILES": PROFILES, "CADMUS_LAYOUT_IMAGE_PROFILES": PROFILES, "CADMUS_LAYOUT_IMAGE_MAX_CONCURRENT": "4", "CADMUS_IMAGE_TAG": "7"})
    assert set(doc["services"]) == {"parser", "ocr-route-sidecar", "layout-image-sidecar"}
    r, li = doc["services"]["ocr-route-sidecar"], doc["services"]["layout-image-sidecar"]
    assert r["image"] == "cadmus-parser-ocr-sidecar:7" and li["image"] == "cadmus-parser-layout-sidecar:7" and r["networks"] == ["parse-ocr-route", "public"]
    assert json.loads(r["environment"]["CADMUS_OCR_PROFILES"])["fast"]["token"] == overlay.derive("w-secret", "ocr-route", "fast")  # the variables the sidecar code reads; role-specific tokens
    assert li["environment"]["CADMUS_LAYOUT_MAX_CONCURRENT"] == "4" and "CADMUS_LAYOUT_IMAGE_PROFILES" not in li["environment"]
    table = json.loads(doc["services"]["parser"]["environment"]["CADMUS_OCR_ROUTE_TABLE"])
    assert table["fast"]["url"] == "http://ocr-route-sidecar:8080" and table["fast"]["token"] == overlay.derive("w-secret", "ocr-route", "fast")
    assert overlay.derive("w-secret", "ocr-route", "fast") != overlay.derive("w-secret", "ocr", "fast")


def test_serving_containers_only_when_enabled_pinned_and_reachable_by_the_sidecars():
    assert set(overlay.overlay({**BASE, "CADMUS_OCR_PROFILES": PROFILES})["services"]) == {"parser", "ocr-sidecar"}  # nothing by default
    doc = overlay.overlay({**BASE, "CADMUS_OCR_PROFILES": PROFILES, "CADMUS_ASR_PROFILES": PROFILES, "CADMUS_SERVE_LIGHTON": "1", "CADMUS_SERVE_MINERU": "1", "CADMUS_SERVE_MINERU_ARGS": "--max-model-len 4096",
                           "CADMUS_SERVE_PLACEMENT": "node.labels.gpu == true"})
    assert {n for n in doc["services"] if n.startswith("serve-")} == {"serve-lighton", "serve-mineru"}
    lo = doc["services"]["serve-lighton"]
    assert lo["image"].startswith("vllm/vllm-openai:v") and lo["command"][:3] == ["lightonai/LightOnOCR-3-4B", "--revision", "b71010f095dc3735de7ee6b9969bff8f8f50b39a"] and "8000" in lo["command"]
    assert doc["services"]["serve-mineru"]["command"][-2:] == ["--max-model-len", "4096"] and lo["deploy"]["placement"]["constraints"] == ["node.labels.gpu == true"]
    assert lo["networks"] == ["serve", "public"] and "serve" in doc["services"]["ocr-sidecar"]["networks"] and "serve" not in doc["services"]["parser"]["networks"] if "networks" in doc["services"]["parser"] else True
    assert doc["networks"]["serve"] == {"driver": "overlay", "internal": True} and doc["volumes"] == {"cadmus-models": {}}
    assert "serve" not in overlay.overlay({**BASE, "CADMUS_ASR_PROFILES": PROFILES, "CADMUS_SERVE_GRANITE": "1"})["services"]["asr-sidecar"]["networks"]  # only the ocr and layout sidecars talk to them


def test_no_secret_reaches_a_service_that_does_not_need_it():
    doc = overlay.overlay({**BASE, "CADMUS_OCR_PROFILES": PROFILES, "CADMUS_ASR_PROFILES": PROFILES, "CADMUS_PROXY_TOKEN": "p", "CADMUS_DEV_STORE": "s:1"})
    assert not [k for k in doc["services"]["parser"]["environment"] if k.endswith("_PROFILES")]  # upstream keys never on the parser
    for f, other in (("ocr", "asr"), ("asr", "ocr")):
        env = json.dumps(doc["services"][f"{f}-sidecar"]["environment"])
        assert "w-secret" not in env and "p" != env and f"CADMUS_{other.upper()}" not in env and overlay.derive("w-secret", other, "fast") not in env
    assert "CADMUS_PROXY_TOKEN" not in doc["services"]["blob-sidecar"]["environment"] and "w-secret" not in json.dumps(doc["services"]["blob-sidecar"])


def test_errors():
    with pytest.raises(SystemExit, match="derived"):
        overlay.overlay({**BASE, "CADMUS_OCR_PROFILES": '{"a": {"token": "mine", "model": "m"}}'})
    with pytest.raises(SystemExit, match="CADMUS_WRAPPER_TOKEN"):
        overlay.overlay({"CADMUS_OCR_PROFILES": PROFILES})
    with pytest.raises(SystemExit, match="JSON object"):
        overlay.overlay({**BASE, "CADMUS_OCR_PROFILES": "[1]"})


def test_cli_reads_the_environment_and_prints_yaml_readable_json(capsys, monkeypatch):
    monkeypatch.setattr("sys.argv", ["overlay"])
    monkeypatch.setattr("os.environ", {**BASE, "CADMUS_OCR_PROFILES": PROFILES})
    overlay.main()
    doc = yaml.safe_load(capsys.readouterr().out)
    assert doc == json.loads(json.dumps(doc)) and "ocr-sidecar" in doc["services"]
    monkeypatch.setattr("os.environ", {**BASE, "CADMUS_OCR_PROFILES": json.dumps({"a": {"base_url": "http://u", "model": "m", "api_key": "k$1"}})})
    overlay.main()
    assert "k$$1" in capsys.readouterr().out  # a literal $ survives `docker stack deploy`'s interpolation
    monkeypatch.setattr("sys.argv", ["overlay", "--ocr"])
    with pytest.raises(SystemExit):
        overlay.main()


def test_static_stack_file_keeps_the_parser_off_the_internet():
    base = yaml.safe_load(open(STACK))
    assert base["services"]["blob-sidecar"]["networks"] == ["parse-egress", "public"] and "public" not in base["services"]["parser"]["networks"]
    assert all(base["networks"][n]["internal"] for n in ("parse-egress", "parse-ocr"))
    env = base["services"]["parser"]["environment"]
    assert not [k for k in env if k.endswith("_PROFILES") or "_TABLE" in k] and not [k for k in base["services"]["blob-sidecar"]["environment"] if k != "CADMUS_PROXY_TOKEN" and k != "CADMUS_PROXY_ALLOW"]
    assert "RESEARCH_BLOB_OPTIONS" not in env and "BLOB_TOKEN_SECRET" not in env and "RESEARCH_BLOB_URL" not in env  # no store, no secret: it all comes per job
    assert set(base["services"]["parser"]["cap_add"]) == {"SETUID", "SETGID", "CHOWN", "KILL", "SETPCAP"} and base["services"]["parser"]["cap_drop"] == ["ALL"]


def test_config_env_example_documents_every_admin_facing_variable():
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
    used = set()
    for d, _, fs in os.walk(root):
        if set(os.path.relpath(d, root).split(os.sep)) & {".git", "tests", "docs", ".venv"}:
            continue
        for f in fs:
            if f.endswith((".py", ".yml", ".sh")) or f == "Dockerfile":
                used |= set(re.findall(r"CADMUS_[A-Z0-9_]+", open(os.path.join(d, f)).read()))
    internal = {"CADMUS_URL", "CADMUS_TOKEN", "CADMUS_PROXY_HOST", "CADMUS_REPLICA_ID", "CADMUS_PARSE_SCRATCH", "CADMUS_PARSE_UID_BASE", "CADMUS_PARSE_PORT", "CADMUS_LAYOUT_CHAIN", "CADMUS_LAYOUT_IMAGE_CHAIN", "CADMUS_OCR_REOCR"}
    is_internal = lambda v: v.endswith("_") or v in internal or re.fullmatch(r"CADMUS_(OCR|OCR_ROUTE|OCR_FRAMES|ASR|CAPTION|LAYOUT|LAYOUT_IMAGE)(_FALLBACK)?(_URL|_TOKEN|_TABLE|_ADMIN_TOKEN|_PORT)?|CADMUS_(ASR|CAPTION)_FALLBACK", v)  # noqa: E731
    documented = set(re.findall(r"^#?(CADMUS_[A-Z0-9_]+)=", open(os.path.join(root, "config.env.example")).read(), re.M))
    assert "CADMUS_PARSE_LIMITS" in used and "CADMUS_OCR_PROFILES" in used  # the scan found the code
    assert {v for v in used if not is_internal(v)} - documented == set()
    assert not [v for v in documented if "_TABLE" in v or v.endswith("_ADMIN_TOKEN")]  # generated, not configuration


def test_reocr_is_copied_into_the_ocr_table_only():
    profiles = json.dumps({"a": {"model": "m", "reocr": True}, "b": {"model": "m"}})
    env = overlay.overlay({**BASE, "CADMUS_OCR_PROFILES": profiles, "CADMUS_OCR_ROUTE_PROFILES": profiles})["services"]["parser"]["environment"]
    table = json.loads(env["CADMUS_OCR_TABLE"])
    assert table["a"]["reocr"] is True and "reocr" not in table["b"] and "reocr" not in env["CADMUS_OCR_ROUTE_TABLE"]

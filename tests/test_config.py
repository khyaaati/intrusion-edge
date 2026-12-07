import json

import pytest

from edge.config import RuntimeConfigStore, load_settings, validate_patch

CLASSES = ["person", "dog", "cell phone"]


def test_valid_patch_is_accepted_and_normalised():
    accepted, rejected = validate_patch(
        {"classes": ["dog", " person ", "dog"], "conf_threshold": "0.6", "rotation": 180}, CLASSES
    )
    assert rejected == {}
    assert accepted == {"classes": ["dog", "person"], "conf_threshold": 0.6, "rotation": 180}


@pytest.mark.parametrize(
    "patch",
    [
        {"classes": ["unicorn"]},
        {"conf_threshold": 2},
        {"rotation": 45},
        {"enabled": "yes"},
        {"stream_transport": "udp"},
        {"nope": 1},
    ],
)
def test_invalid_values_are_rejected(patch):
    accepted, rejected = validate_patch(patch, CLASSES)
    assert accepted == {} and list(rejected) == list(patch)


def test_store_applies_good_keys_and_keeps_others():
    store = RuntimeConfigStore()
    store.available_classes = CLASSES
    accepted, rejected = store.apply({"classes": ["cell phone"], "rotation": 45})
    assert accepted == {"classes": ["cell phone"]} and "rotation" in rejected
    cfg = store.get()
    assert cfg.classes == ["cell phone"] and cfg.rotation == 180  # default kept


def test_load_settings_file_and_env(tmp_path, monkeypatch):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"device_id": "pi9", "backend_url": "https://x.example", "camera": {"fps": 10}}))
    monkeypatch.setenv("EDGE_DEVICE_TOKEN", "secret")
    s = load_settings(p)
    assert s.device_id == "pi9" and s.camera.fps == 10 and s.device_token == "secret"
    assert s.events_topic == "intrusion/pi9/events"
    assert s.ws_ingest_url == "wss://x.example/ws/ingest/pi9"


def test_unknown_settings_key_fails(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(json.dumps({"devcie_id": "typo"}))
    with pytest.raises(ValueError):
        load_settings(p)


def test_classes_keep_requested_order_so_shadow_delta_clears():
    accepted, rejected = validate_patch({"classes": ["person", "cell phone", "person", " "]})
    assert rejected == {}
    assert accepted["classes"] == ["person", "cell phone"]

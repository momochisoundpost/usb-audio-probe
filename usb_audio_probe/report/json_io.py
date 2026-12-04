from __future__ import annotations

import dataclasses
import json
import re
import types
from pathlib import Path
from typing import Any, Union, get_args, get_origin, get_type_hints

from usb_audio_probe.models import SCHEMA_VERSION, ProbeDossier


def sanitize_slug(text: str, vid: int, pid: int) -> str:
    """Build a filesystem-safe lowercase slug ending in -<vid>-<pid>."""
    cleaned = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if not cleaned:
        cleaned = "usb-audio"
    return f"{cleaned}-{vid:04x}-{pid:04x}"


def _convert_dict_key(key: Any, key_type: Any) -> Any:
    if key_type is int and not isinstance(key, int):
        return int(key)
    if key_type is str and not isinstance(key, str):
        return str(key)
    return key


def _deserialize_value(value: Any, expected_type: Any) -> Any:
    if value is None:
        return None

    origin = get_origin(expected_type)
    args = get_args(expected_type)

    if origin is Union or origin is getattr(types, "UnionType", None):
        non_none = [arg for arg in args if arg is not type(None)]
        if len(non_none) == 1:
            return _deserialize_value(value, non_none[0])
        return value

    if dataclasses.is_dataclass(expected_type) and isinstance(expected_type, type):
        if not isinstance(value, dict):
            raise ValueError(
                f"Expected object for dataclass {expected_type.__name__}, got {type(value).__name__}"
            )
        hints = get_type_hints(expected_type)
        kwargs: dict[str, Any] = {}
        for f in dataclasses.fields(expected_type):
            if f.name in value:
                field_type = hints.get(f.name, Any)
                kwargs[f.name] = _deserialize_value(value[f.name], field_type)
        return expected_type(**kwargs)

    if origin is list:
        if not isinstance(value, list):
            raise ValueError(f"Expected list, got {type(value).__name__}")
        item_type = args[0] if args else Any
        return [_deserialize_value(item, item_type) for item in value]

    if origin is dict:
        if not isinstance(value, dict):
            raise ValueError(f"Expected dict, got {type(value).__name__}")
        key_type = args[0] if len(args) >= 1 else Any
        val_type = args[1] if len(args) >= 2 else Any
        return {
            _convert_dict_key(k, key_type): _deserialize_value(v, val_type)
            for k, v in value.items()
        }

    return value


def write_dossier_json(dossier: ProbeDossier, path: Path) -> None:
    """Serialize a ProbeDossier to a versioned JSON sidecar file."""
    if dossier.schema_version != SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported schema_version {dossier.schema_version!r}; expected {SCHEMA_VERSION!r}"
        )
    out_path = Path(path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = dataclasses.asdict(dossier)
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def load_dossier_json(path: Path) -> ProbeDossier:
    """Load and validate a ProbeDossier from a versioned JSON sidecar file."""
    in_path = Path(path)
    raw_text = in_path.read_text(encoding="utf-8")
    data = json.loads(raw_text)
    if not isinstance(data, dict):
        raise ValueError("Dossier JSON root must be an object")
    schema_version = data.get("schema_version")
    if schema_version != SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported or missing schema_version {schema_version!r}; expected {SCHEMA_VERSION!r}"
        )
    return _deserialize_value(data, ProbeDossier)

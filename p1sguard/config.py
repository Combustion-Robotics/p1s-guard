import copy
import json
import math
import os
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PRINTGUARD_DIR = ROOT / "models" / "printguard-standard"
OBICO_MODEL = ROOT / "models" / "obico" / "model.onnx"
DATA_DIR = ROOT / "data"

DEFAULTS = {
    "printer": {"ip": "", "access_code": "", "serial": ""},
    "ntfy": {"server": "https://ntfy.sh", "topic": "", "token": ""},
    "detection": {
        "crop": [],
        "printguard_threshold": 0.85,
        "printguard_consecutive": 2,
        "printguard_blur_px": 2.5,
        "obico_enabled": False,
        "obico_interval_s": 5.0,
        "obico_sensitivity": 1.2,
        "threads": 4,
    },
    "alerts": {"camera_offline_s": 300, "fallback_rearm_h": 6},
    "web": {"enabled": True, "bind": "0.0.0.0", "port": 8080},
    "debug": {
        "save_frames_printguard": 0.4,
        "save_frames_obico": 0.3,
        "max_saved_frames": 500,
        "log_every_s": 60,
    },
}


SECRETS = {("printer", "access_code"), ("ntfy", "token")}
MASK = "********"


def redacted(cfg: dict) -> dict:
    """Config safe to show in the web UI (no access code, no ntfy token)."""
    out = copy.deepcopy(cfg)
    for sec, key in SECRETS:
        out[sec][key] = MASK if out[sec][key] else ""
    return out


def configured(cfg: dict) -> bool:
    """Enough to run: printer IP, access code and an ntfy topic."""
    return bool(cfg["printer"]["ip"] and cfg["printer"]["access_code"] and cfg["ntfy"]["topic"])


def load(path: Path) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    user = {}
    if path.exists():
        with open(path, "rb") as f:
            user = tomllib.load(f)
    for section, values in user.items():
        if section not in cfg:
            raise ValueError(f"{path}: unknown section [{section}]")
        for key, value in values.items():
            if key not in cfg[section]:
                raise ValueError(f"{path}: unknown key {section}.{key}")
            cfg[section][key] = value
    validate(cfg)
    return cfg


def validate(cfg: dict):
    crop = cfg["detection"]["crop"]
    if crop and (len(crop) != 4 or not all(0 <= v <= 1 for v in crop)):
        raise ValueError("detection.crop must be [] or [x, y, w, h] as fractions 0-1")
    if not 0 < cfg["detection"]["printguard_threshold"] <= 1:
        raise ValueError("detection.printguard_threshold must be between 0 and 1")
    if cfg["detection"]["printguard_consecutive"] < 1 or cfg["detection"]["threads"] < 1:
        raise ValueError("detection.printguard_consecutive and detection.threads must be at least 1")
    if not 1 <= cfg["web"]["port"] <= 65535:
        raise ValueError("web.port must be 1-65535")


def _coerce(default, value, name: str):
    """Turns a value from the web form into the type of its default."""
    if isinstance(default, bool):
        if not isinstance(value, bool):
            raise ValueError(f"{name} must be true or false")
        return value
    if isinstance(default, (int, float)):
        try:
            v = float(value)
        except (TypeError, ValueError):
            raise ValueError(f"{name} must be a number") from None
        if not math.isfinite(v):
            raise ValueError(f"{name} must be a number")
        if isinstance(default, int):
            if not v.is_integer():
                raise ValueError(f"{name} must be a whole number")
            return int(v)
        return v
    if isinstance(default, list):
        if not isinstance(value, list):
            raise ValueError(f"{name} must be a list")
        return [_coerce(0.0, v, name) for v in value]
    return str(value).strip()


def apply_update(path: Path, update: dict) -> dict:
    """Merges settings from the web UI into the config file. Empty/masked secrets keep their old value."""
    cfg = load(path)
    for section, values in update.items():
        if section not in cfg or not isinstance(values, dict):
            raise ValueError(f"unknown section [{section}]")
        for key, value in values.items():
            if key not in cfg[section]:
                raise ValueError(f"unknown key {section}.{key}")
            if (section, key) in SECRETS and value in (None, "", MASK):
                continue
            cfg[section][key] = _coerce(DEFAULTS[section][key], value, f"{section}.{key}")
    validate(cfg)
    save(path, cfg)
    return cfg


def _toml(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, list):
        return "[" + ", ".join(_toml(x) for x in v) + "]"
    return json.dumps(str(v))  # JSON string escapes are valid TOML basic strings


def save(path: Path, cfg: dict):
    lines = ["# Written by the p1s-guard web UI. config.example.toml explains each setting.", ""]
    for section, values in cfg.items():
        lines.append(f"[{section}]")
        lines += [f"{k} = {_toml(v)}" for k, v in values.items()]
        lines.append("")
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # holds the access code
    with os.fdopen(fd, "w") as f:
        f.write("\n".join(lines))
    os.replace(tmp, path)

import copy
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
        "printguard_blur_px": 3.5,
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


def redacted(cfg: dict) -> dict:
    """Config safe to show in the web UI (no access code, no ntfy token)."""
    out = copy.deepcopy(cfg)
    out["printer"]["access_code"] = "********" if out["printer"]["access_code"] else ""
    out["ntfy"]["token"] = "********" if out["ntfy"]["token"] else ""
    return out


def load(path: Path) -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    with open(path, "rb") as f:
        user = tomllib.load(f)
    for section, values in user.items():
        if section not in cfg:
            raise ValueError(f"{path}: unknown section [{section}]")
        for key, value in values.items():
            if key not in cfg[section]:
                raise ValueError(f"{path}: unknown key {section}.{key}")
            cfg[section][key] = value
    if not cfg["printer"]["ip"] or not cfg["printer"]["access_code"]:
        raise ValueError(f"{path}: printer.ip and printer.access_code are required")
    crop = cfg["detection"]["crop"]
    if crop and (len(crop) != 4 or not all(0 <= v <= 1 for v in crop)):
        raise ValueError("detection.crop must be [] or [x, y, w, h] as fractions 0-1")
    return cfg

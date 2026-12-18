import json
import os
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = ROOT / "configs"


def setting(name: str, default: str) -> str:
    return os.environ.get(name, default)


def load_config(name: str | None = None) -> dict:
    selected = name or setting("CONFIG_NAME", "baseline")
    if selected not in {"baseline", "candidate"}:
        raise ValueError(f"Unknown config: {selected}")
    return json.loads((CONFIG_DIR / f"{selected}.json").read_text(encoding="utf-8"))

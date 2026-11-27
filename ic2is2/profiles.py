"""Resolve bundled or user-supplied experiment profiles and local FMU assets."""

from __future__ import annotations

import json
from pathlib import Path

from .store import validate_profile


PROFILE_DIR = Path(__file__).with_name("profiles")


def profile_names() -> list[str]:
    return sorted(path.stem for path in PROFILE_DIR.glob("*.json"))


def load_profile(name_or_file: str) -> dict:
    if name_or_file in profile_names():
        path = PROFILE_DIR / f"{name_or_file}.json"
    else:
        path = Path(name_or_file)
        if not path.is_file():
            raise ValueError(f"Unknown profile '{name_or_file}'. Use 'profiles' to list the bundled profiles.")
    profile = json.loads(path.read_text(encoding="utf-8"))
    validate_profile(profile)
    return profile


def resolve_fmu(profile: dict, executor_root: Path, override: Path | None = None) -> Path:
    if override is None:
        root = executor_root.resolve()
        path = (root / profile["fmuPath"]).resolve()
        if not path.is_relative_to(root):
            raise ValueError("Profile fmuPath must stay inside the Executor checkout. Use --fmu for an external path.")
    else:
        path = override.resolve()
    if not path.is_file() or path.suffix.lower() != ".fmu":
        raise ValueError(f"Expected an FMU file at {path}. Use --fmu to specify a local asset.")
    return path

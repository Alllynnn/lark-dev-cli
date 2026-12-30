"""Local default app selection for developer commands."""

from __future__ import annotations

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..config import DATA_DIR
from .safety import validate_id


def _path(path: Path | None) -> Path:
    return path if path is not None else DATA_DIR / "dev_context.json"


def load_context(path: Path | None = None) -> dict:
    try:
        data = json.loads(_path(path).read_text(encoding="utf-8"))
        if isinstance(data, dict) and "app_id" in data:
            validate_id(data["app_id"], "app_id")
            return data
    except (OSError, ValueError):
        pass
    return {}


def get_default_app_id(path: Path | None = None) -> str | None:
    env = os.environ.get("LARKX_DEV_APP_ID")
    return validate_id(env, "app_id") if env else load_context(path).get("app_id")


def set_default_app_id(app_id: str, *, label: str = "", path: Path | None = None) -> dict:
    data = {"app_id": validate_id(app_id, "app_id"), "label": label}
    target = _path(path)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Keep the temporary file private and on the same filesystem for atomic replacement.
    stream = NamedTemporaryFile("w", encoding="utf-8", dir=target.parent, delete=False)
    tmp = Path(stream.name)
    try:
        with stream:
            tmp.chmod(0o600)
            json.dump(data, stream, ensure_ascii=False, indent=2)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return data


def clear_default_app_id(path: Path | None = None) -> bool:
    try:
        _path(path).unlink()
    except FileNotFoundError:
        return False
    return True


def resolve_app_id(explicit: str | None, *, path: Path | None = None) -> str:
    if explicit is not None:
        return validate_id(explicit, "app_id")
    default = get_default_app_id(path)
    if not default:
        raise ValueError("未指定 app_id，请传入 app_id 或先执行 `lark-dev use <app_id>` 设置默认应用")
    return default

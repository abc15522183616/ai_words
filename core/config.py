"""读写本地 ``config.json``，并处理模型配置回退与 API Key 脱敏。"""

from __future__ import annotations

import copy
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Mapping

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = PROJECT_ROOT / "config.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "vision_model": {
        "base_url": "https://api.deepseek.com/v1",
        "api_key": "",
        "model": "qwen-vl-max",
    },
    "sentence_model": {
        "base_url": "",
        "api_key": "",
        "model": "",
    },
    "timeout_seconds": 60,
}

MODEL_FIELDS = ("base_url", "api_key", "model")


def _resolve_config_path(config_path: str | os.PathLike[str] | None) -> Path:
    return CONFIG_PATH if config_path is None else Path(config_path)


def _normalise_model_config(
    value: Any,
    fallback: Mapping[str, str],
    label: str,
) -> dict[str, str]:
    if value is None:
        return dict(fallback)
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} 必须是 JSON 对象")

    result: dict[str, str] = {}
    for field in MODEL_FIELDS:
        raw = value.get(field, fallback[field])
        if not isinstance(raw, str):
            raise ValueError(f"{label}.{field} 必须是字符串")
        result[field] = raw.strip()
    return result


def _normalise_timeout(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("timeout_seconds 必须是正整数")
    if isinstance(value, int):
        timeout = value
    elif isinstance(value, str):
        try:
            timeout = int(value.strip(), 10)
        except ValueError as exc:
            raise ValueError("timeout_seconds 必须是正整数") from exc
    else:
        raise ValueError("timeout_seconds 必须是正整数")

    if timeout <= 0:
        raise ValueError("timeout_seconds 必须是正整数")
    return timeout


def _normalise_config(raw: Any) -> dict[str, Any]:
    """合并默认值、校验类型，并只保留规范中的配置字段。"""

    if not isinstance(raw, Mapping):
        raise ValueError("config.json 的顶层必须是 JSON 对象")

    default_vision = DEFAULT_CONFIG["vision_model"]
    default_sentence = DEFAULT_CONFIG["sentence_model"]
    return {
        "vision_model": _normalise_model_config(
            raw.get("vision_model"), default_vision, "vision_model"
        ),
        "sentence_model": _normalise_model_config(
            raw.get("sentence_model"), default_sentence, "sentence_model"
        ),
        "timeout_seconds": _normalise_timeout(
            raw.get("timeout_seconds", DEFAULT_CONFIG["timeout_seconds"])
        ),
    }


def _serialise_config(config: Mapping[str, Any]) -> str:
    return json.dumps(config, ensure_ascii=False, indent=2) + "\n"


def load_config(
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """加载配置；文件不存在时创建脱敏默认文件，已有文件绝不覆盖。

    返回的字典会合并缺失字段的默认值，但合并不写回磁盘。
    """

    path = _resolve_config_path(config_path)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = _serialise_config(copy.deepcopy(DEFAULT_CONFIG))
        try:
            # ``x`` 模式保证并发初始化时也只会创建，不会覆盖已有的用户配置。
            with path.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
        except FileExistsError:
            pass

    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"config.json 必须是 UTF-8 编码的 JSON：{path}") from exc

    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"config.json 不是合法 JSON（{path}）：{exc.msg}") from exc

    return _normalise_config(raw)


def save_config(
    config: Mapping[str, Any],
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """校验并以原子替换方式写入完整配置，返回规范化后的副本。"""

    path = _resolve_config_path(config_path)
    normalised = _normalise_config(config)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = _serialise_config(normalised)

    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise
    return normalised


def get_vision_model_config(
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, str]:
    """返回主多模态模型配置的副本。"""

    return dict(load_config(config_path)["vision_model"])


def get_sentence_model_config(
    config_path: str | os.PathLike[str] | None = None,
) -> dict[str, str]:
    """返回造句模型配置；``api_key`` 或 ``model`` 为空时回退到视觉模型。"""

    config = load_config(config_path)
    vision = dict(config["vision_model"])
    sentence = dict(config["sentence_model"])
    if not sentence["api_key"] or not sentence["model"]:
        return vision
    return sentence


def mask_api_key(api_key: str | None) -> str:
    """生成适合展示的脱敏 API Key，绝不返回完整密钥。

    长 Key 仅保留前三和后四位；短 Key 全部以星号隐藏。
    """

    if api_key is None:
        return ""
    if not isinstance(api_key, str):
        raise TypeError("api_key 必须是字符串或 None")
    value = api_key.strip()
    if not value:
        return ""
    if len(value) <= 12:
        return "*" * len(value)
    return f"{value[:3]}{'*' * 8}{value[-4:]}"


__all__ = [
    "CONFIG_PATH",
    "DEFAULT_CONFIG",
    "MODEL_FIELDS",
    "PROJECT_ROOT",
    "get_sentence_model_config",
    "get_vision_model_config",
    "load_config",
    "mask_api_key",
    "save_config",
]

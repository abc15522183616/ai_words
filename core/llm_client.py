"""OpenAI 兼容的多模态导词、顽固词造句与容错封装。

本模块的公开函数只通过 OpenAI 官方 SDK 访问兼容接口。业务调用方可使用
``extract_words`` 完成分级提词、用 ``generate_stubborn_sentence`` 编写助记例句，
或直接通过 ``generate_sentence_for_word`` 与本地数据库联动。
"""

from __future__ import annotations

import base64
import json
import math
import re
import time
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

from openai import OpenAI

from . import config, db, prompts

_RESPONSE_SNIPPET_LIMIT = 500
_THINK_BLOCK_RE = re.compile(r"<think\b[^>]*>.*?</think\s*>", re.IGNORECASE | re.DOTALL)
_THINK_TAG_RE = re.compile(r"</?think\b[^>]*>", re.IGNORECASE)
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)
_WORD_TOKEN_RE = re.compile(r"[a-z]+(?:'[a-z]+)?")
_TARGET_MARKER_RE = re.compile(r"\[\[([^\[\]]*)\]\]")
_VOWELS = frozenset("aeiou")

# 常见的英语不规则词形，保证模型按词形变化（例如 cling → clung）标记时仍能校验通过。
_IRREGULAR_FORMS: dict[str, frozenset[str]] = {
    "be": frozenset({"am", "is", "are", "was", "were", "been", "being"}),
    "begin": frozenset({"began", "begun"}),
    "break": frozenset({"broke", "broken"}),
    "bring": frozenset({"brought"}),
    "build": frozenset({"built"}),
    "buy": frozenset({"bought"}),
    "catch": frozenset({"caught"}),
    "choose": frozenset({"chose", "chosen"}),
    "cling": frozenset({"clung"}),
    "come": frozenset({"came"}),
    "do": frozenset({"does", "did", "done"}),
    "draw": frozenset({"drew", "drawn"}),
    "drive": frozenset({"drove", "driven"}),
    "fall": frozenset({"fell", "fallen"}),
    "feel": frozenset({"felt"}),
    "find": frozenset({"found"}),
    "get": frozenset({"got", "gotten"}),
    "give": frozenset({"gave", "given"}),
    "go": frozenset({"goes", "went", "gone"}),
    "grow": frozenset({"grew", "grown"}),
    "have": frozenset({"has", "had", "having"}),
    "hide": frozenset({"hid", "hidden"}),
    "hold": frozenset({"held"}),
    "keep": frozenset({"kept"}),
    "know": frozenset({"knew", "known"}),
    "lead": frozenset({"led"}),
    "leave": frozenset({"left"}),
    "lose": frozenset({"lost"}),
    "make": frozenset({"made"}),
    "meet": frozenset({"met"}),
    "pay": frozenset({"paid"}),
    "read": frozenset({"read"}),
    "rise": frozenset({"rose", "risen"}),
    "run": frozenset({"ran"}),
    "say": frozenset({"said"}),
    "see": frozenset({"saw", "seen"}),
    "send": frozenset({"sent"}),
    "sit": frozenset({"sat"}),
    "sleep": frozenset({"slept"}),
    "speak": frozenset({"spoke", "spoken"}),
    "spend": frozenset({"spent"}),
    "stand": frozenset({"stood"}),
    "steal": frozenset({"stole", "stolen"}),
    "take": frozenset({"took", "taken"}),
    "teach": frozenset({"taught"}),
    "tell": frozenset({"told"}),
    "think": frozenset({"thought"}),
    "understand": frozenset({"understood"}),
    "wear": frozenset({"wore", "worn"}),
    "win": frozenset({"won"}),
    "write": frozenset({"wrote", "written"}),
}


def _truncate_snippet(raw_response: Any) -> str:
    if raw_response is None:
        return ""
    text = raw_response if isinstance(raw_response, str) else str(raw_response)
    text = text.strip()
    if len(text) <= _RESPONSE_SNIPPET_LIMIT:
        return text
    return text[:_RESPONSE_SNIPPET_LIMIT] + "…"


class LLMResponseError(RuntimeError):
    """模型响应无法解析或不符合输出契约。

    ``response_snippet`` 保存截断后的原始响应片段，同时会出现在异常文本中，便于日志排查。
    """

    def __init__(self, message: str, raw_response: Any = "") -> None:
        self.message = message
        self.response_snippet = _truncate_snippet(raw_response)
        detail = message
        if self.response_snippet:
            detail += f"；原始响应片段：{self.response_snippet!r}"
        super().__init__(detail)


def strip_thinking_blocks(raw_text: str) -> str:
    """移除 ``<think>...</think>`` 推理段，返回供 JSON 提取的正文。"""

    if not isinstance(raw_text, str):
        raise TypeError("raw_text 必须是字符串")
    without_blocks = _THINK_BLOCK_RE.sub("", raw_text)
    return _THINK_TAG_RE.sub("", without_blocks).strip()


def extract_json_object(raw_text: str) -> dict[str, Any]:
    """从模型纯文本回复中提取最外层合法 JSON 对象。

    优先解析 ```json 代码块；若没有可用代码块，则跳过解释文字并扫描首个
    可完整解码的 JSON 对象。任何失败都会抛出带响应片段的 :class:`LLMResponseError`。
    """

    if not isinstance(raw_text, str):
        raise LLMResponseError("模型返回内容不是字符串", raw_text)

    cleaned = strip_thinking_blocks(raw_text)
    if not cleaned:
        raise LLMResponseError("模型返回为空，未找到 JSON 对象", raw_text)

    for block in _FENCED_JSON_RE.finditer(cleaned):
        candidate = block.group(1).strip()
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value

    decoder = json.JSONDecoder()
    for index, character in enumerate(cleaned):
        if character != "{":
            continue
        try:
            value, _ = decoder.raw_decode(cleaned, index)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value

    raise LLMResponseError("无法从模型响应中提取合法 JSON 对象", raw_text)


def clean_word_items(raw_items: Any) -> list[dict[str, Any]]:
    """清洗并去重提取结果中的词条，按重要度降序返回。

    空词条、非对象、非 1~5 整数的 ``importance`` 或空 ``meaning`` 会被过滤；
    ``reason`` 始终规范化为字符串。重复词优先保留重要度更高的一条，同分时
    保留释义更长（更完整）的一条，再按原始顺序稳定排序。
    """

    if not isinstance(raw_items, list):
        raise ValueError("items 必须是 JSON 数组")

    chosen: dict[str, dict[str, Any]] = {}
    for raw_item in raw_items:
        if not isinstance(raw_item, Mapping):
            continue

        raw_word = raw_item.get("word")
        raw_meaning = raw_item.get("meaning")
        importance = raw_item.get("importance")
        if not isinstance(raw_word, str) or not raw_word.strip():
            continue
        if not isinstance(raw_meaning, str) or not raw_meaning.strip():
            continue
        if (
            isinstance(importance, bool)
            or not isinstance(importance, int)
            or not 1 <= importance <= 5
        ):
            continue

        word = raw_word.strip()
        meaning = raw_meaning.strip()
        raw_reason = raw_item.get("reason", "")
        if raw_reason is None:
            reason = ""
        elif isinstance(raw_reason, str):
            reason = raw_reason.strip()
        else:
            reason = str(raw_reason).strip()

        candidate = {
            "word": word,
            "meaning": meaning,
            "importance": importance,
            "reason": reason,
        }
        word_key = word.casefold()
        existing = chosen.get(word_key)
        if (
            existing is None
            or importance > existing["importance"]
            or (
                importance == existing["importance"]
                and len(meaning) > len(existing["meaning"])
            )
        ):
            chosen[word_key] = candidate

    return sorted(
        chosen.values(), key=lambda item: item["importance"], reverse=True
    )


def _coerce_timeout(timeout_seconds: Any) -> float:
    if isinstance(timeout_seconds, bool) or not isinstance(
        timeout_seconds, (int, float)
    ):
        raise ValueError("timeout_seconds 必须是正数")
    value = float(timeout_seconds)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("timeout_seconds 必须是正数")
    return value


def _resolve_timeout_seconds(
    timeout_seconds: float | int | None,
    config_path: str | Path | None,
) -> float:
    if timeout_seconds is not None:
        return _coerce_timeout(timeout_seconds)
    return _coerce_timeout(config.load_config(config_path)["timeout_seconds"])


def _validate_model_config(
    model_config: Mapping[str, Any],
) -> tuple[str, str, str]:
    if not isinstance(model_config, Mapping):
        raise ValueError(
            "model_config 必须是包含 base_url、api_key、model 的配置字典"
        )

    raw_api_key = model_config.get("api_key")
    raw_model = model_config.get("model")
    api_key = raw_api_key.strip() if isinstance(raw_api_key, str) else ""
    model_name = raw_model.strip() if isinstance(raw_model, str) else ""
    if not api_key or not model_name:
        raise ValueError("请先在设置中配置模型 API Key 与模型名称")

    raw_base_url = model_config.get("base_url", "")
    if raw_base_url is None:
        base_url = ""
    elif isinstance(raw_base_url, str):
        base_url = raw_base_url.strip()
    else:
        raise ValueError("model_config.base_url 必须是字符串")
    return api_key, base_url, model_name


def _create_client_and_model(
    model_config: Mapping[str, Any], timeout_seconds: float | int
) -> tuple[OpenAI, str]:
    api_key, base_url, model_name = _validate_model_config(model_config)
    timeout = _coerce_timeout(timeout_seconds)
    kwargs: dict[str, Any] = {"api_key": api_key}
    if base_url:
        kwargs["base_url"] = base_url
    kwargs["timeout"] = timeout
    return OpenAI(**kwargs), model_name


def build_openai_client(
    model_config: Mapping[str, Any], timeout_seconds: float | int = 60
) -> OpenAI:
    """按模型配置和超时秒数创建 ``OpenAI`` 客户端。"""

    client, _ = _create_client_and_model(model_config, timeout_seconds)
    return client


def _normalise_images(images: Any) -> list[tuple[bytes, str]]:
    if images is None:
        return []
    if isinstance(images, (str, bytes, bytearray)):
        raise ValueError("images 必须是 (bytes, mime_type) 的列表")
    try:
        entries = list(images)
    except TypeError as exc:
        raise ValueError("images 必须是 (bytes, mime_type) 的列表") from exc

    normalised: list[tuple[bytes, str]] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, (tuple, list)) or len(entry) != 2:
            raise ValueError(f"images[{index}] 必须是 (bytes, mime_type) 二元组")
        raw_data, raw_mime = entry
        if not isinstance(raw_data, (bytes, bytearray)):
            raise ValueError(f"images[{index}] 的图片内容必须是 bytes")
        if not isinstance(raw_mime, str) or not raw_mime.strip():
            raise ValueError(f"images[{index}] 的 MIME 类型不能为空")
        mime = raw_mime.strip().lower()
        if not mime.startswith("image/"):
            raise ValueError(f"images[{index}] 的 MIME 类型必须以 image/ 开头")
        if not raw_data:
            raise ValueError(f"images[{index}] 的图片内容不能为空")
        normalised.append((bytes(raw_data), mime))
    return normalised


def _build_user_content(
    text: str, images: list[tuple[bytes, str]]
) -> str | list[dict[str, Any]]:
    if not images:
        return text

    parts: list[dict[str, Any]] = []
    if text:
        parts.append({"type": "text", "text": text})
    for image_bytes, mime in images:
        encoded = base64.b64encode(image_bytes).decode("ascii")
        parts.append(
            {
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{encoded}"},
            }
        )
    return parts


def _response_text(response: Any) -> str:
    try:
        content = response.choices[0].message.content
    except (AttributeError, IndexError, KeyError, TypeError) as exc:
        raise LLMResponseError(
            "模型响应为空或缺少 choices[0].message.content", repr(response)
        ) from exc
    if not isinstance(content, str) or not content.strip():
        snippet = content if isinstance(content, str) else repr(content)
        raise LLMResponseError("模型未返回有效文本内容", snippet)
    return content


def extract_words(
    text: str | None = None,
    images: list[tuple[bytes, str]] | None = None,
    template_content: str | None = None,
    stage: str | None = None,
    model_config: Mapping[str, Any] | None = None,
    *,
    timeout_seconds: float | int | None = None,
    config_path: str | Path | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """调用多模态模型提取并分级词汇，返回全部、选中（2~5 分）和过滤（1 分）三组。"""

    if not isinstance(template_content, str) or not template_content.strip():
        raise ValueError("template_content 不能为空")
    if not isinstance(stage, str) or not stage.strip():
        raise ValueError("stage 不能为空")
    if text is not None and not isinstance(text, str):
        raise ValueError("text 必须是字符串或 None")

    clean_text = text.strip() if isinstance(text, str) else ""
    normalised_images = _normalise_images(images)
    if not clean_text and not normalised_images:
        raise ValueError("至少提供 text 或 images 之一")
    if model_config is None:
        model_config = config.get_vision_model_config(config_path)
    timeout = _resolve_timeout_seconds(timeout_seconds, config_path)
    client, model_name = _create_client_and_model(model_config, timeout)

    system_prompt = prompts.build_extraction_system_prompt(
        template_content, stage
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {
            "role": "user",
            "content": _build_user_content(clean_text, normalised_images),
        },
    ]
    response = client.chat.completions.create(
        model=model_name, messages=messages
    )
    raw_text = _response_text(response)
    payload = extract_json_object(raw_text)
    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        raise LLMResponseError("模型返回的 JSON 缺少 items 数组", raw_text)

    items = clean_word_items(raw_items)
    return {
        "items": items,
        "selected_items": [item for item in items if item["importance"] >= 2],
        "filtered_items": [item for item in items if item["importance"] == 1],
    }


def _regular_forms(base: str) -> frozenset[str]:
    forms = {
        base,
        base + "s",
        base + "es",
        base + "ed",
        base + "d",
        base + "ing",
        base + "er",
        base + "est",
        base + "ly",
    }
    if len(base) > 1 and base.endswith("e"):
        forms.add(base[:-1] + "ing")
    if len(base) > 1 and base.endswith("y") and base[-2] not in _VOWELS:
        stem = base[:-1]
        forms.update(
            {
                stem + "ies",
                stem + "ied",
                stem + "ier",
                stem + "iest",
                stem + "ily",
            }
        )
    if (
        len(base) >= 3
        and base[-1] not in _VOWELS
        and base[-1] not in "wxy"
        and base[-2] in _VOWELS
        and base[-3] not in _VOWELS
    ):
        doubled = base + base[-1]
        forms.update(
            {doubled + "ed", doubled + "ing", doubled + "er", doubled + "est"}
        )
    return frozenset(forms)


@lru_cache(maxsize=512)
def _token_form_matches(base: str, form: str) -> bool:
    if base == form:
        return True
    if form in _IRREGULAR_FORMS.get(base, frozenset()):
        return True
    return form in _regular_forms(base)


def _target_tokens(text: str) -> list[str]:
    return _WORD_TOKEN_RE.findall(text.casefold())


def _is_target_form(marker_text: str, target_word: str) -> bool:
    marker = marker_text.strip()
    target = target_word.strip()
    if not marker:
        return False
    if " ".join(marker.split()).casefold() == " ".join(target.split()).casefold():
        return True

    marker_tokens = _target_tokens(marker)
    target_tokens = _target_tokens(target)
    if not marker_tokens or len(marker_tokens) != len(target_tokens):
        return False
    return all(
        _token_form_matches(base, form)
        for base, form in zip(target_tokens, marker_tokens)
    )


def _target_boundary_pattern(target_word: str) -> re.Pattern[str]:
    pieces = [re.escape(piece) for piece in target_word.split()]
    body = r"\s+".join(pieces)
    return re.compile(
        r"(?<![A-Za-z0-9_])" + body + r"(?![A-Za-z0-9_])",
        re.IGNORECASE,
    )


def _ensure_target_marker(
    sentence: str, target_word: str, raw_response: str
) -> str:
    markers = _TARGET_MARKER_RE.findall(sentence)
    if markers:
        if any(_is_target_form(marker, target_word) for marker in markers):
            return sentence
        raise LLMResponseError(
            "例句中的 [[...]] 标记未包围目标词或其合法词形", raw_response
        )

    match = _target_boundary_pattern(target_word).search(sentence)
    if match is None:
        raise LLMResponseError(
            "例句未包含目标词，且没有可用的 [[...]] 标记", raw_response
        )
    start, end = match.span()
    return sentence[:start] + "[[" + sentence[start:end] + "]]" + sentence[end:]


def _sentence_user_prompt(
    word: str, meaning: str, stage: str | None
) -> str:
    lines = [f"目标词：{word}", f"中文释义：{meaning}"]
    if stage:
        lines.append(f"目标阶段：{stage}")
    lines.append("请严格遵循系统提示词，只返回规定的 JSON 对象。")
    return "\n".join(lines)


def generate_stubborn_sentence(
    word: str,
    meaning: str,
    stage: str | None = None,
    model_config: Mapping[str, Any] | None = None,
    *,
    timeout_seconds: float | int | None = None,
    config_path: str | Path | None = None,
) -> dict[str, str]:
    """为顽固词生成并校验带 ``[[...]]`` 目标词标记的助记例句。

    默认调用 ``config.get_sentence_model_config()``（留空自动回退视觉模型）。
    若模型漏写双中括号，会先尝试用忽略大小写的词边界正则给首次出现的原词补标记；
    仍定位不到目标词或已有标记不合法时抛出 :class:`LLMResponseError`。
    """

    if not isinstance(word, str) or not word.strip():
        raise ValueError("word 必须是非空字符串")
    if not isinstance(meaning, str) or not meaning.strip():
        raise ValueError("meaning 必须是非空字符串")
    target_word = word.strip()
    target_meaning = meaning.strip()

    if stage is not None and not isinstance(stage, str):
        raise ValueError("stage 必须是字符串或 None")
    stage_value = stage.strip() if isinstance(stage, str) else None
    if stage_value == "":
        stage_value = None

    if model_config is None:
        model_config = config.get_sentence_model_config(config_path)
    timeout = _resolve_timeout_seconds(timeout_seconds, config_path)
    client, model_name = _create_client_and_model(model_config, timeout)

    messages = [
        {"role": "system", "content": prompts.SENTENCE_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": _sentence_user_prompt(
                target_word, target_meaning, stage_value
            ),
        },
    ]
    response = client.chat.completions.create(
        model=model_name, messages=messages
    )
    raw_text = _response_text(response)
    payload = extract_json_object(raw_text)

    raw_sentence = payload.get("example_sentence")
    raw_translation = payload.get("sentence_translation")
    if not isinstance(raw_sentence, str) or not raw_sentence.strip():
        raise LLMResponseError(
            "模型返回缺少非空的 example_sentence", raw_text
        )
    if not isinstance(raw_translation, str) or not raw_translation.strip():
        raise LLMResponseError(
            "模型返回缺少非空的 sentence_translation", raw_text
        )

    example_sentence = _ensure_target_marker(
        raw_sentence.strip(), target_word, raw_text
    )
    return {
        "example_sentence": example_sentence,
        "sentence_translation": raw_translation.strip(),
    }


def _error_text(exc: Exception) -> str:
    message = str(exc).strip()
    return _truncate_snippet(message or type(exc).__name__)


def generate_sentence_for_word(
    word_key: str,
    db_path: str | Path | None = None,
    config_path: str | Path | None = None,
) -> tuple[bool, dict[str, Any] | str]:
    """查库、生成例句并写回状态的线程安全封装。

    成功返回 ``(True, 更新后的词条)``；任何配置、网络、解析或写回异常都返回
    ``(False, 中文错误消息)``，并尽力将 ``sentence_status`` 写为 ``failed``。
    失败时保留原例句与翻译，不会清空已有内容，也不会向调用线程抛出异常。
    """

    record: dict[str, Any] | None = None
    try:
        record = db.get_word(word_key, db_path=db_path)
        if record is None:
            return False, f"未找到词条：{word_key}"

        generated = generate_stubborn_sentence(
            record["word"],
            record["meaning"],
            config_path=config_path,
        )
        updated = db.update_sentence(
            record["word_key"],
            generated["example_sentence"],
            generated["sentence_translation"],
            "ready",
            db_path=db_path,
        )
        return True, updated
    except Exception as exc:
        error_message = _error_text(exc)
        if record is not None:
            try:
                db.update_sentence(
                    record["word_key"],
                    record["example_sentence"],
                    record["sentence_translation"],
                    "failed",
                    db_path=db_path,
                )
            except Exception:
                # 状态回写失败也不能让后台线程崩溃，原始错误更有诊断价值。
                pass
        return False, error_message


def _probe_response_snippet(response: Any) -> str:
    try:
        content = response.choices[0].message.content
    except (AttributeError, IndexError, KeyError, TypeError):
        return ""
    if not isinstance(content, str):
        return ""
    return " ".join(content.split())[:120]


def test_model_connection(
    model_config: Mapping[str, Any], timeout_seconds: float | int = 15
) -> dict[str, Any]:
    """发送极短探测请求测试模型连通性，始终返回统一结果字典而不抛异常。"""

    started = time.perf_counter()
    try:
        client, model_name = _create_client_and_model(
            model_config, timeout_seconds
        )
        response = client.chat.completions.create(
            model=model_name,
            messages=[
                {
                    "role": "user",
                    "content": "请只回复 OK，用于 API 连通性测试。",
                }
            ],
            max_tokens=16,
        )
        reply = _probe_response_snippet(response)
        latency_ms = int(round((time.perf_counter() - started) * 1000))
        message = "连接成功" + (f"：{reply}" if reply else "")
        return {"ok": True, "message": message, "latency_ms": latency_ms}
    except Exception as exc:
        latency_ms = int(round((time.perf_counter() - started) * 1000))
        return {
            "ok": False,
            "message": f"连接失败：{_error_text(exc)}",
            "latency_ms": latency_ms,
        }


__all__ = [
    "LLMResponseError",
    "build_openai_client",
    "clean_word_items",
    "extract_json_object",
    "extract_words",
    "generate_sentence_for_word",
    "generate_stubborn_sentence",
    "strip_thinking_blocks",
    "test_model_connection",
]

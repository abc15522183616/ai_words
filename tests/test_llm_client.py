from __future__ import annotations

import base64
import copy
import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core import config, db, llm_client, prompts

MODEL_CONFIG = {
    "base_url": "https://vision.example.test/v1",
    "api_key": "sk-vision-test-key",
    "model": "vision-test-model",
}
SENTENCE_CONFIG = {
    "base_url": "https://sentence.example.test/v1",
    "api_key": "sk-sentence-test-key",
    "model": "sentence-test-model",
}
TEMPLATE_CONTENT = "请根据当前阶段对词汇进行 1~5 分分级。"
STAGE = "四级"

PNG_BYTES = b"\x89PNG\r\n\x1a\nfake-png-content"
JPEG_BYTES = b"\xff\xd8\xff\xe0fake-jpeg-content"


@pytest.fixture(autouse=True)
def _forbid_real_openai(monkeypatch: pytest.MonkeyPatch) -> None:
    """任何测试都不得意外构造真实 SDK 客户端，更不允许发起外网请求。"""

    def _forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("测试中禁止构造真实 OpenAI 客户端")

    monkeypatch.setattr(llm_client, "OpenAI", _forbidden)


@pytest.fixture
def openai_cls(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    mock_cls = MagicMock(name="OpenAI")
    monkeypatch.setattr(llm_client, "OpenAI", mock_cls)
    return mock_cls


@pytest.fixture
def db_file(tmp_path: Path) -> Path:
    path = tmp_path / "data" / "vocab.db"
    db.init_db(
        db_path=path,
        legacy_progress_path=tmp_path / "missing-progress.json",
    )
    return path


def _response(content: str) -> MagicMock:
    response = MagicMock()
    response.choices = [MagicMock(message=MagicMock(content=content))]
    return response


def _configure_completion(openai_cls: MagicMock, content: str) -> MagicMock:
    create = openai_cls.return_value.chat.completions.create
    create.side_effect = None
    create.return_value = _response(content)
    return create


def _extraction_json(items: list[dict]) -> str:
    return json.dumps({"items": items}, ensure_ascii=False)


def _call_extract(
    openai_cls: MagicMock, raw_response: str, **overrides: object
) -> tuple[dict, MagicMock]:
    create = _configure_completion(openai_cls, raw_response)
    params: dict[str, object] = {
        "text": "Some English text.",
        "template_content": TEMPLATE_CONTENT,
        "stage": STAGE,
        "model_config": MODEL_CONFIG,
        "timeout_seconds": 7,
    }
    params.update(overrides)
    return llm_client.extract_words(**params), create


def _add_word(db_file: Path) -> dict:
    return db.upsert_words(
        [
            {
                "word": "ubiquitous",
                "meaning": "无处不在的；普遍存在的",
                "importance": 4,
                "reason": "阅读高频词",
            }
        ],
        db_path=db_file,
    )[0]


# ---------------------------------------------------------------------------
# 客户端构建与 JSON 提取
# ---------------------------------------------------------------------------


def test_build_openai_client_uses_config_and_timeout(openai_cls: MagicMock) -> None:
    sentinel = MagicMock(name="client")
    openai_cls.return_value = sentinel

    result = llm_client.build_openai_client(MODEL_CONFIG, timeout_seconds=12.5)

    assert result is sentinel
    openai_cls.assert_called_once_with(
        api_key=MODEL_CONFIG["api_key"],
        base_url=MODEL_CONFIG["base_url"],
        timeout=12.5,
    )


@pytest.mark.parametrize(
    "model_config",
    [
        {"base_url": "https://x.test/v1", "api_key": "", "model": "m"},
        {"base_url": "https://x.test/v1", "api_key": "   ", "model": "m"},
        {"base_url": "https://x.test/v1", "api_key": "sk-test", "model": ""},
        {"base_url": "https://x.test/v1", "api_key": "sk-test", "model": "  "},
        {"base_url": "https://x.test/v1", "api_key": "sk-test"},
    ],
)
def test_build_openai_client_requires_api_key_and_model(
    openai_cls: MagicMock, model_config: dict
) -> None:
    with pytest.raises(ValueError, match="请先在设置中配置模型 API Key 与模型名称"):
        llm_client.build_openai_client(model_config, timeout_seconds=10)
    openai_cls.assert_not_called()


def test_extract_json_object_handles_thinking_fences_and_prose() -> None:
    raw = (
        "<think>先分析 {不是结果}，再检查 JSON。</think>\n"
        "下面是最终结果：\n"
        "```json\n"
        '{"items": [{"word": "apple", "meaning": "苹果", "importance": 4, '
        '"reason": "测试"}], "meta": {"nested": true}}\n'
        "```\n"
        "以上为全部内容。"
    )

    parsed = llm_client.extract_json_object(raw)

    assert parsed["items"][0]["word"] == "apple"
    assert parsed["meta"] == {"nested": True}
    assert llm_client.strip_thinking_blocks("<think>推理</think>\n正文") == "正文"
    assert llm_client.strip_thinking_blocks("A<THINK>x</THINK>B") == "AB"


def test_extract_json_object_handles_unfenced_outer_object_with_prose_braces() -> None:
    raw = '说明里的 {不是合法 JSON} 只是干扰，真正结果是：{"items": [], "nested": {"a": 1}} 谢谢。'

    parsed = llm_client.extract_json_object(raw)

    assert parsed == {"items": [], "nested": {"a": 1}}


def test_extract_json_object_error_carries_truncated_raw_snippet() -> None:
    raw = "抱歉，这不是 JSON：" + "x" * 750 + " UNIQUE_TAIL_MARKER"

    with pytest.raises(llm_client.LLMResponseError) as excinfo:
        llm_client.extract_json_object(raw)

    error = excinfo.value
    assert len(error.response_snippet) <= 501
    assert error.response_snippet.endswith("…")
    assert raw[:40] in error.response_snippet
    assert "UNIQUE_TAIL_MARKER" not in error.response_snippet
    assert "UNIQUE_TAIL_MARKER" not in str(error)
    assert "原始响应片段" in str(error)


# ---------------------------------------------------------------------------
# 清洗、去重、分级与多模态 payload
# ---------------------------------------------------------------------------


def test_clean_word_items_validates_dedupes_and_sorts() -> None:
    raw_items = [
        {"word": " Ubiquitous ", "meaning": "无处不在的", "importance": 4, "reason": "初版"},
        {
            "word": "ubiquitous",
            "meaning": "无处不在的；普遍存在的",
            "importance": 4,
            "reason": "更完整的释义",
        },
        {"word": "CLING", "meaning": "粘住", "importance": 2, "reason": "低分版本"},
        {"word": "cling", "meaning": "粘住；紧握", "importance": 3},
        {"word": "basic", "meaning": "基础的", "importance": 1, "reason": "过于基础"},
        {"word": " filtered ", "meaning": "被过滤的", "importance": 1},
        {"word": "bad-zero", "meaning": "坏", "importance": 0},
        {"word": "bad-six", "meaning": "坏", "importance": 6},
        {"word": "bad-string", "meaning": "坏", "importance": "5"},
        {"word": "bad-bool", "meaning": "坏", "importance": True},
        {"word": "bad-float", "meaning": "坏", "importance": 4.0},
        {"word": "   ", "meaning": "空词", "importance": 5},
        {"word": "empty-meaning", "meaning": "  ", "importance": 5},
        {"word": "missing-meaning", "importance": 4},
        {"word": "no-reason", "meaning": "保留空理由", "importance": 2},
        "not-a-mapping",
        {"word": 123, "meaning": "非字符串", "importance": 5},
    ]

    cleaned = llm_client.clean_word_items(raw_items)

    assert [item["word"] for item in cleaned] == [
        "ubiquitous",
        "cling",
        "no-reason",
        "basic",
        "filtered",
    ]
    assert [item["importance"] for item in cleaned] == [4, 3, 2, 1, 1]
    assert cleaned[0]["meaning"] == "无处不在的；普遍存在的"
    assert cleaned[0]["reason"] == "更完整的释义"
    assert cleaned[1]["reason"] == ""
    assert cleaned[2]["reason"] == ""
    assert set(cleaned[0]) == {"word", "meaning", "importance", "reason"}

    with pytest.raises(ValueError, match="items 必须是 JSON 数组"):
        llm_client.clean_word_items({"word": "apple"})


def test_extract_words_pure_text_payload_prompt_and_split(openai_cls: MagicMock) -> None:
    raw = _extraction_json(
        [
            {"word": "apple", "meaning": "苹果", "importance": 5, "reason": "核心词"},
            {"word": "account for", "meaning": "解释；占", "importance": 3, "reason": "搭配"},
            {"word": "simple", "meaning": "简单的", "importance": 1, "reason": "过于基础"},
        ]
    )

    result, create = _call_extract(
        openai_cls, raw, text="  Apple is mentioned repeatedly.  ", timeout_seconds=9
    )

    assert [item["word"] for item in result["items"]] == [
        "apple",
        "account for",
        "simple",
    ]
    assert [item["word"] for item in result["selected_items"]] == [
        "apple",
        "account for",
    ]
    assert [item["word"] for item in result["filtered_items"]] == ["simple"]
    assert set(result) == {"items", "selected_items", "filtered_items"}

    openai_cls.assert_called_once_with(
        api_key=MODEL_CONFIG["api_key"],
        base_url=MODEL_CONFIG["base_url"],
        timeout=9.0,
    )
    create.assert_called_once()
    kwargs = create.call_args.kwargs
    assert kwargs["model"] == MODEL_CONFIG["model"]
    assert kwargs["messages"] == [
        {
            "role": "system",
            "content": prompts.build_extraction_system_prompt(TEMPLATE_CONTENT, STAGE),
        },
        {"role": "user", "content": "Apple is mentioned repeatedly."},
    ]


def test_extract_words_single_image_uses_data_url(openai_cls: MagicMock) -> None:
    result, create = _call_extract(
        openai_cls,
        _extraction_json([]),
        text=None,
        images=[(PNG_BYTES, "image/png")],
    )

    assert result == {"items": [], "selected_items": [], "filtered_items": []}
    user_content = create.call_args.kwargs["messages"][1]["content"]
    assert isinstance(user_content, list)
    assert len(user_content) == 1
    assert user_content[0]["type"] == "image_url"
    png_b64 = base64.b64encode(PNG_BYTES).decode("ascii")
    assert user_content[0]["image_url"] == {
        "url": f"data:image/png;base64,{png_b64}"
    }


def test_extract_words_multi_image_and_text_payload(openai_cls: MagicMock) -> None:
    _, create = _call_extract(
        openai_cls,
        _extraction_json([]),
        text="请分析这两张图片。",
        images=[(PNG_BYTES, "image/png"), (JPEG_BYTES, "image/jpeg")],
    )

    user_content = create.call_args.kwargs["messages"][1]["content"]
    assert user_content[0] == {"type": "text", "text": "请分析这两张图片。"}
    assert len(user_content) == 3
    assert user_content[1]["type"] == "image_url"
    assert user_content[2]["type"] == "image_url"
    assert user_content[1]["image_url"]["url"] == (
        "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode("ascii")
    )
    assert user_content[2]["image_url"]["url"] == (
        "data:image/jpeg;base64," + base64.b64encode(JPEG_BYTES).decode("ascii")
    )


def test_extract_words_handles_think_and_code_fence_end_to_end(
    openai_cls: MagicMock,
) -> None:
    raw = (
        "<think>模型内部的推理 {不能作为结果}</think>\n"
        "```json\n"
        + _extraction_json(
            [
                {"word": "latent", "meaning": "潜在的", "importance": 2, "reason": "阅读词"}
            ]
        )
        + "\n```\n"
        "请查收。"
    )

    result, _ = _call_extract(openai_cls, raw)

    assert result["selected_items"] == [
        {
            "word": "latent",
            "meaning": "潜在的",
            "importance": 2,
            "reason": "阅读词",
        }
    ]
    assert result["filtered_items"] == []


@pytest.mark.parametrize(
    "inputs",
    [
        {"text": None, "images": None},
        {"text": None, "images": []},
        {"text": "", "images": None},
        {"text": "   ", "images": []},
    ],
)
def test_extract_words_requires_text_or_images(
    openai_cls: MagicMock, inputs: dict
) -> None:
    with pytest.raises(ValueError, match="至少提供 text 或 images 之一"):
        llm_client.extract_words(
            template_content=TEMPLATE_CONTENT,
            stage=STAGE,
            model_config=MODEL_CONFIG,
            timeout_seconds=7,
            **inputs,
        )
    openai_cls.assert_not_called()


def test_extract_words_rejects_invalid_image_mime(openai_cls: MagicMock) -> None:
    with pytest.raises(ValueError, match="MIME 类型必须以 image/ 开头"):
        llm_client.extract_words(
            text="Some text",
            images=[(b"not-an-image", "text/plain")],
            template_content=TEMPLATE_CONTENT,
            stage=STAGE,
            model_config=MODEL_CONFIG,
            timeout_seconds=7,
        )
    openai_cls.assert_not_called()


def test_extract_words_malformed_json_raises_response_error(
    openai_cls: MagicMock,
) -> None:
    raw = (
        "<think>解析中断</think>\n"
        '```json\n{"items": [{"word": "apple", "meaning": "苹果"\n```'
    )
    _configure_completion(openai_cls, raw)

    with pytest.raises(llm_client.LLMResponseError) as excinfo:
        llm_client.extract_words(
            text="apple",
            template_content=TEMPLATE_CONTENT,
            stage=STAGE,
            model_config=MODEL_CONFIG,
            timeout_seconds=7,
        )

    assert excinfo.value.response_snippet == raw.strip()
    assert "原始响应片段" in str(excinfo.value)
    openai_cls.return_value.chat.completions.create.assert_called_once()


def test_extract_words_missing_items_array_raises_response_error(
    openai_cls: MagicMock,
) -> None:
    raw = json.dumps({"words": ["apple"]})
    _configure_completion(openai_cls, raw)

    with pytest.raises(llm_client.LLMResponseError, match="缺少 items 数组"):
        llm_client.extract_words(
            text="apple",
            template_content=TEMPLATE_CONTENT,
            stage=STAGE,
            model_config=MODEL_CONFIG,
            timeout_seconds=7,
        )


def test_extract_words_defaults_to_vision_config_and_timeout(
    openai_cls: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    vision_getter = MagicMock(return_value=MODEL_CONFIG)
    load_config = MagicMock(return_value={"timeout_seconds": 41})
    monkeypatch.setattr(llm_client.config, "get_vision_model_config", vision_getter)
    monkeypatch.setattr(llm_client.config, "load_config", load_config)
    create = _configure_completion(openai_cls, _extraction_json([]))

    result = llm_client.extract_words(
        text="A short paragraph.",
        template_content=TEMPLATE_CONTENT,
        stage=STAGE,
    )

    assert result == {"items": [], "selected_items": [], "filtered_items": []}
    vision_getter.assert_called_once_with(None)
    load_config.assert_called_once_with(None)
    openai_cls.assert_called_once_with(
        api_key=MODEL_CONFIG["api_key"],
        base_url=MODEL_CONFIG["base_url"],
        timeout=41.0,
    )
    create.assert_called_once()


# ---------------------------------------------------------------------------
# 顽固词造句与标记修复
# ---------------------------------------------------------------------------


def test_generate_stubborn_sentence_uses_default_config_and_accepts_inflection(
    openai_cls: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    sentence_getter = MagicMock(return_value=SENTENCE_CONFIG)
    load_config = MagicMock(return_value={"timeout_seconds": 27})
    monkeypatch.setattr(
        llm_client.config, "get_sentence_model_config", sentence_getter
    )
    monkeypatch.setattr(llm_client.config, "load_config", load_config)
    raw = json.dumps(
        {
            "example_sentence": "Despite the strong evidence, he still [[clung]] to his outdated beliefs.",
            "sentence_translation": "尽管证据确凿，他依然固守着自己过时的观念。",
        },
        ensure_ascii=False,
    )
    create = _configure_completion(openai_cls, raw)

    result = llm_client.generate_stubborn_sentence(
        "cling", "坚持；固守", stage="六级"
    )

    assert result == {
        "example_sentence": "Despite the strong evidence, he still [[clung]] to his outdated beliefs.",
        "sentence_translation": "尽管证据确凿，他依然固守着自己过时的观念。",
    }
    sentence_getter.assert_called_once_with(None)
    load_config.assert_called_once_with(None)
    openai_cls.assert_called_once_with(
        api_key=SENTENCE_CONFIG["api_key"],
        base_url=SENTENCE_CONFIG["base_url"],
        timeout=27.0,
    )
    create.assert_called_once()
    kwargs = create.call_args.kwargs
    assert kwargs["model"] == SENTENCE_CONFIG["model"]
    assert kwargs["messages"][0] == {
        "role": "system",
        "content": prompts.SENTENCE_SYSTEM_PROMPT,
    }
    user_prompt = kwargs["messages"][1]["content"]
    assert kwargs["messages"][1]["role"] == "user"
    assert "cling" in user_prompt
    assert "坚持；固守" in user_prompt
    assert "六级" in user_prompt


def test_generate_stubborn_sentence_repairs_missing_marker(
    openai_cls: MagicMock,
) -> None:
    raw = json.dumps(
        {
            "example_sentence": "Smartphones have become ubiquitous in modern life.",
            "sentence_translation": "智能手机在现代生活中已经无处不在。",
        },
        ensure_ascii=False,
    )
    _configure_completion(openai_cls, raw)

    result = llm_client.generate_stubborn_sentence(
        "ubiquitous",
        "无处不在的",
        model_config=MODEL_CONFIG,
        timeout_seconds=7,
    )

    assert result["example_sentence"] == (
        "Smartphones have become [[ubiquitous]] in modern life."
    )
    assert "[[ubiquitous]]" in result["example_sentence"]
    assert result["example_sentence"].count("[[") == 1


@pytest.mark.parametrize(
    "payload",
    [
        {
            "example_sentence": "Smartphones are [[everywhere]] now.",
            "sentence_translation": "智能手机现在无处不在。",
        },
        {
            "example_sentence": "Modern life is busy and noisy.",
            "sentence_translation": "现代生活忙碌又嘈杂。",
        },
        {
            "example_sentence": "Smartphones are [[ubiquitous]] now.",
            "sentence_translation": "   ",
        },
        {"example_sentence": "[[ubiquitous]]", "sentence_translation": None},
        {"example_sentence": "   ", "sentence_translation": "翻译"},
    ],
)
def test_generate_stubborn_sentence_rejects_invalid_payload(
    openai_cls: MagicMock, payload: dict
) -> None:
    raw = json.dumps(payload, ensure_ascii=False)
    _configure_completion(openai_cls, raw)

    with pytest.raises(llm_client.LLMResponseError) as excinfo:
        llm_client.generate_stubborn_sentence(
            "ubiquitous",
            "无处不在的",
            model_config=MODEL_CONFIG,
            timeout_seconds=7,
        )

    assert excinfo.value.response_snippet == raw
    assert "原始响应片段" in str(excinfo.value)


def test_generate_stubborn_sentence_fallback_does_not_match_partial_word(
    openai_cls: MagicMock,
) -> None:
    raw = json.dumps(
        {
            "example_sentence": "Pineapple and apple pie are both on the table.",
            "sentence_translation": "菠萝和苹果派都在桌上。",
        },
        ensure_ascii=False,
    )
    _configure_completion(openai_cls, raw)

    result = llm_client.generate_stubborn_sentence(
        "apple",
        "苹果",
        model_config=MODEL_CONFIG,
        timeout_seconds=7,
    )

    assert result["example_sentence"] == (
        "Pineapple and [[apple]] pie are both on the table."
    )


# ---------------------------------------------------------------------------
# 数据库联动与连通性测试
# ---------------------------------------------------------------------------


def test_generate_sentence_for_word_success_writes_ready(
    db_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = _add_word(db_file)
    config_path = tmp_path / "unused-config.json"
    generate = MagicMock(
        return_value={
            "example_sentence": "Smartphones are [[ubiquitous]] in daily life.",
            "sentence_translation": "智能手机在日常生活中无处不在。",
        }
    )
    monkeypatch.setattr(llm_client, "generate_stubborn_sentence", generate)

    ok, result = llm_client.generate_sentence_for_word(
        "UBIQUITOUS",
        db_path=db_file,
        config_path=config_path,
    )

    assert ok is True
    assert isinstance(result, dict)
    assert result["word_key"] == original["word_key"]
    assert result["example_sentence"] == (
        "Smartphones are [[ubiquitous]] in daily life."
    )
    assert result["sentence_translation"] == "智能手机在日常生活中无处不在。"
    assert result["sentence_status"] == "ready"
    assert db.get_word("ubiquitous", db_file) == result
    generate.assert_called_once_with(
        original["word"],
        original["meaning"],
        config_path=config_path,
    )
    assert not config_path.exists()


def test_generate_sentence_for_word_end_to_end_uses_sentence_model_fallback(
    db_file: Path,
    tmp_path: Path,
    openai_cls: MagicMock,
) -> None:
    original = _add_word(db_file)
    config_path = tmp_path / "config.json"
    custom_config = copy.deepcopy(config.DEFAULT_CONFIG)
    custom_config["vision_model"] = {
        "base_url": "https://vision.example.test/v1",
        "api_key": "sk-vision-e2e-key",
        "model": "vision-e2e-model",
    }
    custom_config["sentence_model"] = {
        "base_url": "",
        "api_key": "",
        "model": "",
    }
    custom_config["timeout_seconds"] = 33
    config.save_config(custom_config, config_path=config_path)
    raw = json.dumps(
        {
            "example_sentence": "Smartphones have become ubiquitous in modern life.",
            "sentence_translation": "智能手机在现代生活中已经无处不在。",
        },
        ensure_ascii=False,
    )
    _configure_completion(openai_cls, raw)

    ok, result = llm_client.generate_sentence_for_word(
        original["word_key"],
        db_path=db_file,
        config_path=config_path,
    )

    assert ok is True
    assert isinstance(result, dict)
    assert result["sentence_status"] == "ready"
    assert result["example_sentence"] == (
        "Smartphones have become [[ubiquitous]] in modern life."
    )
    assert result["sentence_translation"] == "智能手机在现代生活中已经无处不在。"
    assert db.get_word(original["word_key"], db_file) == result
    openai_cls.assert_called_once_with(
        api_key="sk-vision-e2e-key",
        base_url="https://vision.example.test/v1",
        timeout=33.0,
    )


@pytest.mark.parametrize(
    ("error", "expected_fragment"),
    [
        (RuntimeError("network down"), "network down"),
        (llm_client.LLMResponseError("bad json", "raw response"), "bad json"),
        (ValueError("配置无效：缺少 API Key"), "配置无效：缺少 API Key"),
    ],
)
def test_generate_sentence_for_word_failure_writes_failed_without_losing_old_sentence(
    db_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    expected_fragment: str,
) -> None:
    word = _add_word(db_file)
    db.set_stubborn(word["word_key"], True, db_path=db_file)
    db.update_sentence(
        word["word_key"],
        "The old sentence keeps [[ubiquitous]] visible.",
        "旧例句保留原样。",
        "ready",
        db_path=db_file,
    )
    before = db.get_word(word["word_key"], db_file)
    generate = MagicMock(side_effect=error)
    monkeypatch.setattr(llm_client, "generate_stubborn_sentence", generate)

    ok, error_message = llm_client.generate_sentence_for_word(
        word["word_key"], db_path=db_file
    )

    assert ok is False
    assert isinstance(error_message, str)
    assert expected_fragment in error_message
    after = db.get_word(word["word_key"], db_file)
    assert after["sentence_status"] == "failed"
    assert after["example_sentence"] == before["example_sentence"]
    assert after["sentence_translation"] == before["sentence_translation"]
    assert after["is_stubborn"] == 1
    assert generate.call_count == 1


def test_generate_sentence_for_word_missing_word_returns_false(
    db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    generate = MagicMock()
    monkeypatch.setattr(llm_client, "generate_stubborn_sentence", generate)

    ok, error_message = llm_client.generate_sentence_for_word(
        "not-in-dictionary", db_path=db_file
    )

    assert ok is False
    assert isinstance(error_message, str)
    assert "未找到词条" in error_message
    generate.assert_not_called()


def test_generate_sentence_for_word_catches_database_lookup_error(
    db_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lookup = MagicMock(side_effect=RuntimeError("database is locked"))
    monkeypatch.setattr(llm_client.db, "get_word", lookup)

    ok, error_message = llm_client.generate_sentence_for_word(
        "ubiquitous", db_path=db_file
    )

    assert ok is False
    assert isinstance(error_message, str)
    assert "database is locked" in error_message
    lookup.assert_called_once()


def test_test_model_connection_success(openai_cls: MagicMock) -> None:
    create = _configure_completion(openai_cls, "OK")

    result = llm_client.test_model_connection(MODEL_CONFIG)

    assert result["ok"] is True
    assert "连接成功" in result["message"]
    assert "OK" in result["message"]
    assert isinstance(result["latency_ms"], int)
    assert result["latency_ms"] >= 0
    openai_cls.assert_called_once_with(
        api_key=MODEL_CONFIG["api_key"],
        base_url=MODEL_CONFIG["base_url"],
        timeout=15.0,
    )
    create.assert_called_once()
    kwargs = create.call_args.kwargs
    assert kwargs["model"] == MODEL_CONFIG["model"]
    assert kwargs["max_tokens"] == 16
    assert kwargs["messages"][0]["role"] == "user"
    assert isinstance(kwargs["messages"][0]["content"], str)


def test_test_model_connection_network_failure_returns_result(
    openai_cls: MagicMock,
) -> None:
    create = openai_cls.return_value.chat.completions.create
    create.side_effect = RuntimeError("网络不可达")

    result = llm_client.test_model_connection(MODEL_CONFIG, timeout_seconds=9)

    assert result["ok"] is False
    assert "连接失败" in result["message"]
    assert "网络不可达" in result["message"]
    assert isinstance(result["latency_ms"], int)
    assert result["latency_ms"] >= 0
    openai_cls.assert_called_once_with(
        api_key=MODEL_CONFIG["api_key"],
        base_url=MODEL_CONFIG["base_url"],
        timeout=9.0,
    )
    create.assert_called_once()


def test_test_model_connection_missing_config_returns_failure(
    openai_cls: MagicMock,
) -> None:
    result = llm_client.test_model_connection(
        {
            "base_url": "https://x.test/v1",
            "api_key": "",
            "model": "vision-test-model",
        }
    )

    assert result["ok"] is False
    assert "连接失败" in result["message"]
    assert "请先在设置中配置模型 API Key 与模型名称" in result["message"]
    assert isinstance(result["latency_ms"], int)
    openai_cls.assert_not_called()

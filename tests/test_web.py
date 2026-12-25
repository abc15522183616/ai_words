from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import NamedTuple
from unittest.mock import MagicMock
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from core import config, db, llm_client
from web import server
import run_web


class WebEnv(NamedTuple):
    client: TestClient
    db_path: Path
    config_path: Path
    app: server.FastAPI


@pytest.fixture(autouse=True)
def _forbid_real_openai(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*args: object, **kwargs: object) -> None:
        raise AssertionError("测试中禁止构造真实 OpenAI 客户端或发起外网请求")

    monkeypatch.setattr(server.llm_client, "OpenAI", _forbidden)


@pytest.fixture(autouse=True)
def _isolate_windows_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    """测试只读内存状态，绝不读取或写入真实注册表。"""

    monkeypatch.setattr(server.win_utils, "startup_enabled", lambda: False)

    def _forbidden_set_startup(enabled: bool) -> None:
        raise AssertionError("测试中禁止写入真实 Windows 注册表")

    monkeypatch.setattr(server.win_utils, "set_startup", _forbidden_set_startup)


@pytest.fixture
def web_env(tmp_path: Path) -> WebEnv:
    db_path = tmp_path / "data" / "vocab.db"
    config_path = tmp_path / "config.json"
    application = server.create_app(db_path=db_path, config_path=config_path)
    with TestClient(application) as client:
        yield WebEnv(client, db_path, config_path, application)


def _templates(client: TestClient) -> list[dict]:
    response = client.get("/api/prompts")
    assert response.status_code == 200
    return response.json()["items"]


def _word_url(word_key: str, suffix: str = "") -> str:
    return "/api/words/" + quote(word_key, safe="") + suffix


def _assert_no_plaintext_api_key(payload: object, *secrets: str) -> None:
    serialized = json.dumps(payload, ensure_ascii=False)
    for secret in secrets:
        assert secret not in serialized

    def visit(node: object) -> None:
        if isinstance(node, dict):
            assert "api_key" not in node
            for child in node.values():
                visit(child)
        elif isinstance(node, list):
            for child in node:
                visit(child)

    visit(payload)


def _batch(client: TestClient, items: list[dict]) -> dict:
    response = client.post("/api/words/batch", json=items)
    assert response.status_code == 200, response.text
    return response.json()


# ---------------------------------------------------------------------------
# 应用启动、静态页面与导词
# ---------------------------------------------------------------------------


def test_home_static_and_lifespan_initialize_temp_paths(web_env: WebEnv) -> None:
    client = web_env.client

    home = client.get("/")
    assert home.status_code == 200
    assert "text/html" in home.headers["content-type"]
    assert "AI 导词" in home.text
    assert "词库与顽固词" in home.text
    assert "Prompt 工坊" in home.text
    assert "cdn.tailwindcss.com" in home.text
    assert "Ctrl" in home.text
    assert home.text.count('autocomplete="new-password"') >= 2
    assert 'id="auto-start-enabled"' in home.text
    assert "启动词境.vbs" in home.text

    script = client.get("/static/app.js")
    assert script.status_code == 200
    assert "javascript" in script.headers["content-type"]
    assert "escapeHtml" in script.text
    assert "generate-sentence" in script.text
    assert "/api/settings/startup" in script.text
    assert "auto_start_supported" in script.text

    assert web_env.db_path.is_file()
    assert web_env.config_path.is_file()
    assert web_env.db_path.parent.name == "data"

    settings = client.get("/api/settings")
    assert settings.status_code == 200
    assert settings.json()["app_settings"] == {
        "interval": 5,
        "unit": "分钟",
        "corner": "右下角",
        "stubborn_threshold": 3,
    }
    assert settings.json()["models"]["timeout_seconds"] == 60

    words = client.get("/api/words")
    assert words.status_code == 200
    assert words.json() == {
        "items": [],
        "stats": {
            "total_words": 0,
            "stubborn_words": 0,
            "total_correct": 0,
            "total_wrong": 0,
        },
    }
    templates = client.get("/api/prompts").json()
    assert len(templates["items"]) == 3
    assert templates["active_id"] == templates["items"][0]["id"]


def test_extract_accepts_text_and_multiple_images(
    web_env: WebEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = web_env.client
    template = _templates(client)[0]
    expected = {
        "items": [
            {"word": "ubiquitous", "meaning": "无处不在的", "importance": 5, "reason": "核心"},
            {"word": "latent", "meaning": "潜在的", "importance": 3, "reason": "重点"},
            {"word": "basic", "meaning": "基础的", "importance": 1, "reason": "过于基础"},
        ],
        "selected_items": [
            {"word": "ubiquitous", "meaning": "无处不在的", "importance": 5, "reason": "核心"},
            {"word": "latent", "meaning": "潜在的", "importance": 3, "reason": "重点"},
        ],
        "filtered_items": [
            {"word": "basic", "meaning": "基础的", "importance": 1, "reason": "过于基础"}
        ],
    }
    captured: dict[str, object] = {}

    def fake_extract_words(**kwargs: object) -> dict:
        captured.update(kwargs)
        return expected

    monkeypatch.setattr(server.llm_client, "extract_words", fake_extract_words)
    response = client.post(
        "/api/extract",
        data={
            "text": "  A short passage about technology.  ",
            "template_id": str(template["id"]),
            "template_content": "临时微调后的评分标准",
            "stage": "六级",
        },
        files=[
            ("images", ("first.png", b"first-png-bytes", "image/png")),
            ("images", ("second.jpg", b"second-jpeg-bytes", "image/jpeg")),
        ],
    )

    assert response.status_code == 200
    assert response.json() == expected
    assert captured["text"] == "A short passage about technology."
    assert captured["images"] == [
        (b"first-png-bytes", "image/png"),
        (b"second-jpeg-bytes", "image/jpeg"),
    ]
    assert captured["template_content"] == "临时微调后的评分标准"
    assert captured["stage"] == "六级"
    assert captured["config_path"] == web_env.config_path


def test_extract_uses_active_template_when_template_fields_are_omitted(
    web_env: WebEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = web_env.client
    active = client.get("/api/prompts").json()["active_id"]
    template = next(item for item in _templates(client) if item["id"] == active)
    captured: dict[str, object] = {}

    def fake_extract_words(**kwargs: object) -> dict:
        captured.update(kwargs)
        return {"items": [], "selected_items": [], "filtered_items": []}

    monkeypatch.setattr(server.llm_client, "extract_words", fake_extract_words)
    response = client.post("/api/extract", data={"text": "A single paragraph."})

    assert response.status_code == 200
    assert captured["text"] == "A single paragraph."
    assert captured["images"] is None
    assert captured["template_content"] == template["content"]
    assert captured["stage"] == template["stage"]


def test_extract_requires_input_and_explains_missing_configuration(
    web_env: WebEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = web_env.client
    template = _templates(client)[0]
    real_extract_words = server.llm_client.extract_words
    fake = MagicMock(return_value={"items": [], "selected_items": [], "filtered_items": []})
    monkeypatch.setattr(server.llm_client, "extract_words", fake)

    response = client.post("/api/extract", data={"template_id": str(template["id"])})
    assert response.status_code == 400
    assert "至少提供文本或一张图片" in response.json()["detail"]
    fake.assert_not_called()

    # 使用真实的 extract_words 与隔离的空配置：应在调用模型前以 400 返回中文提示。
    monkeypatch.setattr(server.llm_client, "extract_words", real_extract_words)
    missing_key = client.post(
        "/api/extract",
        data={"text": "A paragraph.", "template_id": str(template["id"])},
    )
    assert missing_key.status_code == 400
    assert "请先在设置中配置模型 API Key 与模型名称" in missing_key.json()["detail"]


def test_extract_maps_response_errors_to_502(
    web_env: WebEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = web_env.client
    template = _templates(client)[0]
    error = llm_client.LLMResponseError("无法从模型响应中提取合法 JSON 对象", "not json at all")
    monkeypatch.setattr(
        server.llm_client, "extract_words", MagicMock(side_effect=error)
    )

    response = client.post(
        "/api/extract",
        data={"text": "A paragraph.", "template_id": str(template["id"])},
    )

    assert response.status_code == 502
    detail = response.json()["detail"]
    assert "模型返回内容解析失败" in detail
    assert "not json at all" in detail


# ---------------------------------------------------------------------------
# 词库、导入、URL 编码短语、造句与删除
# ---------------------------------------------------------------------------


def test_words_stats_filters_and_spaced_phrase_patch(web_env: WebEnv) -> None:
    client = web_env.client
    batch = _batch(
        client,
        [
            {
                "word": "be subject to",
                "meaning": "须经……批准；受……支配/影响",
                "importance": 4,
                "reason": "高频短语",
            },
            {
                "word": "ubiquitous",
                "meaning": "无处不在的；普遍存在的",
                "importance": 5,
                "reason": "核心词",
            },
        ],
    )
    assert batch["count"] == 2
    assert [item["word_key"] for item in batch["items"]] == [
        "be subject to",
        "ubiquitous",
    ]

    for _ in range(3):
        _, generated = db.record_review("be subject to", False, db_path=web_env.db_path)
    assert generated is True
    db.record_review("ubiquitous", True, db_path=web_env.db_path)

    response = client.get("/api/words")
    assert response.status_code == 200
    payload = response.json()
    assert payload["stats"] == {
        "total_words": 2,
        "stubborn_words": 1,
        "total_correct": 1,
        "total_wrong": 3,
    }
    by_key = {item["word_key"]: item for item in payload["items"]}
    assert by_key["be subject to"]["net_wrong"] == 3
    assert by_key["be subject to"]["is_stubborn"] == 1
    assert by_key["ubiquitous"]["net_wrong"] == -1

    filtered = client.get("/api/words", params={"search": "subject"}).json()
    assert [item["word_key"] for item in filtered["items"]] == ["be subject to"]
    # 统计卡是全局汇总，不随筛选缩水。
    assert filtered["stats"]["total_words"] == 2
    assert [
        item["word_key"]
        for item in client.get("/api/words", params={"search": "无处不在"}).json()["items"]
    ] == ["ubiquitous"]
    assert [
        item["word_key"]
        for item in client.get("/api/words", params={"importance": 5}).json()["items"]
    ] == ["ubiquitous"]
    assert [
        item["word_key"]
        for item in client.get("/api/words", params={"only_wrong": "true"}).json()["items"]
    ] == ["be subject to"]
    assert [
        item["word_key"]
        for item in client.get("/api/words", params={"only_stubborn": "true"}).json()["items"]
    ] == ["be subject to"]
    combined = client.get(
        "/api/words",
        params={
            "importance": 4,
            "only_wrong": "true",
            "only_stubborn": "true",
        },
    ).json()
    assert [item["word_key"] for item in combined["items"]] == ["be subject to"]

    phrase_url = _word_url("be subject to")
    patched = client.patch(
        phrase_url,
        json={
            "meaning": "须经……批准；受……支配/影响（修订）",
            "importance": 5,
            "is_stubborn": False,
        },
    )
    assert patched.status_code == 200
    updated = patched.json()
    assert updated["word_key"] == "be subject to"
    assert updated["meaning"].endswith("（修订）")
    assert updated["importance"] == 5
    assert updated["is_stubborn"] == 0
    assert updated["wrong"] == 3
    assert updated["correct"] == 0
    assert updated["net_wrong"] == 3
    assert db.get_word("be subject to", web_env.db_path)["is_stubborn"] == 0
    assert client.get("/api/words", params={"only_stubborn": "true"}).json()["items"] == []

    invalid = client.patch(phrase_url, json={"importance": 6})
    assert invalid.status_code == 422
    assert "请求参数校验失败" in invalid.json()["detail"]
    assert client.patch("/api/words/not-found", json={"meaning": "x"}).status_code == 404


def test_spaced_phrase_generate_sentence_failure_preserves_old_sentence_and_delete(
    web_env: WebEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = web_env.client
    _batch(
        client,
        [
            {
                "word": "be subject to",
                "meaning": "受……支配；须经……批准",
                "importance": 4,
            }
        ],
    )
    phrase_url = _word_url("be subject to")
    sentence_url = _word_url("be subject to", "/generate-sentence")
    calls: list[tuple[str, object, object]] = []

    def fake_success(
        word_key: str, db_path: Path | None = None, config_path: Path | None = None
    ) -> tuple[bool, dict]:
        calls.append((word_key, db_path, config_path))
        updated = db.update_sentence(
            word_key,
            "All new staff are [[subject to]] this policy.",
            "所有新员工都受这项政策约束。",
            "ready",
            db_path=db_path,
        )
        return True, updated

    monkeypatch.setattr(server.llm_client, "generate_sentence_for_word", fake_success)
    success = client.post(sentence_url)
    assert success.status_code == 200
    generated = success.json()
    assert generated["word_key"] == "be subject to"
    assert generated["sentence_status"] == "ready"
    assert generated["example_sentence"] == "All new staff are [[subject to]] this policy."
    assert generated["sentence_translation"] == "所有新员工都受这项政策约束。"
    assert generated["net_wrong"] == 0
    assert calls == [("be subject to", web_env.db_path, web_env.config_path)]

    old_sentence = generated["example_sentence"]
    old_translation = generated["sentence_translation"]

    def fake_failure(
        word_key: str, db_path: Path | None = None, config_path: Path | None = None
    ) -> tuple[bool, str]:
        del config_path
        db.update_sentence(
            word_key,
            old_sentence,
            old_translation,
            "failed",
            db_path=db_path,
        )
        return False, "例句服务暂时不可用"

    monkeypatch.setattr(server.llm_client, "generate_sentence_for_word", fake_failure)
    failure = client.post(sentence_url)
    assert failure.status_code == 502
    assert "例句生成失败：例句服务暂时不可用" == failure.json()["detail"]
    saved = db.get_word("be subject to", web_env.db_path)
    assert saved["sentence_status"] == "failed"
    assert saved["example_sentence"] == old_sentence
    assert saved["sentence_translation"] == old_translation

    assert client.post("/api/words/not-found/generate-sentence").status_code == 404

    deleted = client.post(
        "/api/words/delete", json={"word_keys": ["be subject to", "missing"]}
    )
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": 1}
    assert client.get("/api/words").json()["stats"]["total_words"] == 0


def test_import_legacy_csv_and_gbk_txt_merges_into_library(web_env: WebEnv) -> None:
    client = web_env.client
    _batch(
        client,
        [
            {
                "word": "apple",
                "meaning": "苹果",
                "importance": 5,
                "reason": "原有理由",
            }
        ],
    )
    db.record_review("apple", True, db_path=web_env.db_path)

    csv_bytes = (
        "word,meaning\n"
        'apple,"苹果；苹果公司"\n'
        '"be subject to","受……支配；须经……批准"\n'
    ).encode("utf-8-sig")
    response = client.post(
        "/api/words/import-file",
        files={"file": ("legacy.csv", csv_bytes, "text/csv")},
    )
    assert response.status_code == 200
    assert response.json() == {"imported": 2}

    apple = db.get_word("apple", web_env.db_path)
    assert apple["meaning"] == "苹果；苹果公司"
    assert apple["importance"] == 5
    assert apple["correct"] == 1
    assert apple["ai_reason"] == "原有理由"
    assert db.get_word("be subject to", web_env.db_path)["importance"] == 3

    gbk_bytes = "banana，香蕉\n".encode("gbk")
    response = client.post(
        "/api/words/import-file",
        files={"file": ("legacy.TXT", gbk_bytes, "text/plain")},
    )
    assert response.status_code == 200
    assert response.json() == {"imported": 1}
    assert db.get_word("banana", web_env.db_path)["meaning"] == "香蕉"

    wrong_type = client.post(
        "/api/words/import-file",
        files={"file": ("legacy.json", b"{}", "application/json")},
    )
    assert wrong_type.status_code == 400
    assert "仅支持导入 .txt 或 .csv 文件" in wrong_type.json()["detail"]

    malformed = client.post(
        "/api/words/import-file",
        files={"file": ("broken.txt", b"missing-separator\n", "text/plain")},
    )
    assert malformed.status_code == 400
    assert "导入失败" in malformed.json()["detail"]


# ---------------------------------------------------------------------------
# Prompt 工坊
# ---------------------------------------------------------------------------


def test_prompts_crud_activate_reset_and_delete_rules(web_env: WebEnv) -> None:
    client = web_env.client
    listed = client.get("/api/prompts").json()
    assert len(listed["items"]) == 3
    builtin = listed["items"][0]
    assert builtin["is_builtin"] == 1
    assert listed["active_id"] == builtin["id"]
    original_content = builtin["content"]

    created_response = client.post(
        "/api/prompts",
        json={
            "name": "雅思学术词",
            "stage": "雅思",
            "content": "自定义评分标准正文。",
        },
    )
    assert created_response.status_code == 200
    custom = created_response.json()
    assert custom["is_builtin"] == 0
    assert custom["is_active"] == 0
    assert custom["default_content"] == ""

    edited_response = client.put(
        f"/api/prompts/{custom['id']}",
        json={
            "name": "雅思学术词汇",
            "stage": "雅思 A 类",
            "content": "编辑后的自定义评分标准。",
        },
    )
    assert edited_response.status_code == 200
    assert edited_response.json()["name"] == "雅思学术词汇"
    assert edited_response.json()["content"] == "编辑后的自定义评分标准。"

    edit_builtin = client.put(
        f"/api/prompts/{builtin['id']}",
        json={"content": "用户改写的四级正文"},
    )
    assert edit_builtin.status_code == 200
    assert edit_builtin.json()["content"] == "用户改写的四级正文"
    assert edit_builtin.json()["default_content"] == original_content

    reset_builtin = client.post(f"/api/prompts/{builtin['id']}/reset")
    assert reset_builtin.status_code == 200
    assert reset_builtin.json()["content"] == original_content
    assert client.post(f"/api/prompts/{custom['id']}/reset").status_code == 400

    activated = client.post(f"/api/prompts/{custom['id']}/activate")
    assert activated.status_code == 200
    assert activated.json()["is_active"] == 1
    after_activation = client.get("/api/prompts").json()
    assert after_activation["active_id"] == custom["id"]
    assert sum(item["is_active"] for item in after_activation["items"]) == 1

    delete_builtin = client.delete(f"/api/prompts/{builtin['id']}")
    assert delete_builtin.status_code == 400
    assert "内置模板不可删除" in delete_builtin.json()["detail"]
    rename_builtin = client.put(
        f"/api/prompts/{builtin['id']}", json={"name": "改名"}
    )
    assert rename_builtin.status_code == 400

    deleted = client.delete(f"/api/prompts/{custom['id']}")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": True}
    after_delete = client.get("/api/prompts").json()
    assert all(item["id"] != custom["id"] for item in after_delete["items"])
    assert after_delete["active_id"] == builtin["id"]
    assert sum(item["is_active"] for item in after_delete["items"]) == 1

    assert client.delete("/api/prompts/999999").status_code == 404
    assert client.post("/api/prompts/999999/activate").status_code == 404
    assert client.post("/api/prompts/999999/reset").status_code == 404


# ---------------------------------------------------------------------------
# 设置、密钥脱敏、回退与连通性测试
# ---------------------------------------------------------------------------


def test_settings_models_never_expose_plaintext_keys_and_blank_preserves_them(
    web_env: WebEnv,
) -> None:
    client = web_env.client
    initial = client.get("/api/settings")
    assert initial.status_code == 200
    _assert_no_plaintext_api_key(initial.json())
    assert initial.json()["models"]["vision_model"]["has_api_key"] is False
    assert initial.json()["models"]["vision_model"]["api_key_masked"] == ""

    vision_key = "sk-vision-very-secret-123456"
    sentence_key = "sk-sentence-very-secret-654321"
    payload = {
        "vision_model": {
            "base_url": "https://vision.example.test/v1",
            "api_key": vision_key,
            "model": "vision-model-a",
        },
        "sentence_model": {
            "base_url": "https://sentence.example.test/v1",
            "api_key": sentence_key,
            "model": "sentence-model-a",
        },
        "timeout_seconds": 75,
    }
    saved = client.put("/api/settings/models", json=payload)
    assert saved.status_code == 200
    body = saved.json()
    _assert_no_plaintext_api_key(body, vision_key, sentence_key)
    assert body["models"]["vision_model"]["has_api_key"] is True
    assert body["models"]["vision_model"]["api_key_masked"] != vision_key
    assert body["models"]["vision_model"]["api_key_masked"].endswith("3456")
    assert body["models"]["sentence_model"]["has_api_key"] is True
    assert body["models"]["timeout_seconds"] == 75

    raw = config.load_config(web_env.config_path)
    assert raw["vision_model"]["api_key"] == vision_key
    assert raw["sentence_model"]["api_key"] == sentence_key
    assert config.get_sentence_model_config(web_env.config_path) == raw["sentence_model"]

    # api_key 留空且未显式清空：Vision 与 Sentence 的既有 Key 都必须保留。
    preserved = client.put(
        "/api/settings/models",
        json={
            "vision_model": {
                "base_url": "https://vision.example.test/v2",
                "api_key": "",
                "model": "vision-model-b",
            },
            "sentence_model": {
                "base_url": "https://sentence.example.test/v2",
                "api_key": "",
                "model": "sentence-model-b",
            },
            "timeout_seconds": 80,
        },
    )
    assert preserved.status_code == 200
    _assert_no_plaintext_api_key(preserved.json(), vision_key, sentence_key)
    raw_after = config.load_config(web_env.config_path)
    assert raw_after["vision_model"]["api_key"] == vision_key
    assert raw_after["sentence_model"]["api_key"] == sentence_key
    assert raw_after["vision_model"]["model"] == "vision-model-b"
    assert raw_after["timeout_seconds"] == 80


def _configure_two_models(client: TestClient) -> tuple[str, str, str]:
    vision_key = "sk-vision-saved-key-123456"
    payload = {
        "vision_model": {
            "base_url": "https://vision.saved.test/v1",
            "api_key": vision_key,
            "model": "vision-saved",
        },
        "sentence_model": {
            "base_url": "https://sentence.saved.test/v1",
            "api_key": "sk-sentence-saved-key-654321",
            "model": "sentence-saved",
        },
        "timeout_seconds": 60,
    }
    response = client.put("/api/settings/models", json=payload)
    assert response.status_code == 200
    return vision_key, payload["vision_model"]["base_url"], payload["vision_model"]["model"]


def test_settings_sentence_model_clear_via_empty_fields_and_clear_flags(
    web_env: WebEnv,
) -> None:
    client = web_env.client
    vision_key, vision_base_url, vision_model = _configure_two_models(client)
    vision_only = {
        "base_url": vision_base_url,
        "api_key": vision_key,
        "model": vision_model,
    }

    # 方式一：将三个字段全部清空，连已保存的 sentence Key 一起清除并恢复回退。
    cleared_by_empty_fields = client.put(
        "/api/settings/models",
        json={
            "vision_model": {
                "base_url": vision_base_url,
                "api_key": "",
                "model": vision_model,
            },
            "sentence_model": {"base_url": "", "api_key": "", "model": ""},
            "timeout_seconds": 45,
        },
    )
    assert cleared_by_empty_fields.status_code == 200
    assert cleared_by_empty_fields.json()["models"]["sentence_model"]["has_api_key"] is False
    raw = config.load_config(web_env.config_path)
    assert raw["sentence_model"] == {"base_url": "", "api_key": "", "model": ""}
    assert raw["vision_model"]["api_key"] == vision_key
    assert config.get_sentence_model_config(web_env.config_path) == vision_only

    # 重新配置独立造句模型；api_key 留空但未 clear，仍保留。
    second_key = "sk-sentence-second-key-987654"
    second = client.put(
        "/api/settings/models",
        json={
            "vision_model": {
                "base_url": vision_base_url,
                "api_key": "",
                "model": vision_model,
            },
            "sentence_model": {
                "base_url": "https://sentence.second.test/v1",
                "api_key": second_key,
                "model": "sentence-second",
            },
            "timeout_seconds": 45,
        },
    )
    assert second.status_code == 200
    assert config.load_config(web_env.config_path)["sentence_model"]["api_key"] == second_key

    # 方式二：嵌套的 sentence_model.clear_api_key=True。
    cleared_by_nested_flag = client.put(
        "/api/settings/models",
        json={
            "vision_model": {
                "base_url": vision_base_url,
                "api_key": "",
                "model": vision_model,
            },
            "sentence_model": {
                "base_url": "https://sentence.second.test/v1",
                "api_key": "",
                "model": "sentence-second",
                "clear_api_key": True,
            },
            "timeout_seconds": 45,
        },
    )
    assert cleared_by_nested_flag.status_code == 200
    raw = config.load_config(web_env.config_path)
    assert raw["sentence_model"]["api_key"] == ""
    assert config.get_sentence_model_config(web_env.config_path) == vision_only

    # 方式三：兼容顶层 clear_api_key 简写（只作用于 sentence_model）。
    third = client.put(
        "/api/settings/models",
        json={
            "vision_model": {
                "base_url": vision_base_url,
                "api_key": "",
                "model": vision_model,
            },
            "sentence_model": {
                "base_url": "https://sentence.third.test/v1",
                "api_key": "sk-sentence-third-key-000000",
                "model": "sentence-third",
            },
            "timeout_seconds": 45,
        },
    )
    assert third.status_code == 200
    top_level_clear = client.put(
        "/api/settings/models",
        json={
            "vision_model": {
                "base_url": vision_base_url,
                "api_key": "",
                "model": vision_model,
            },
            "sentence_model": {
                "base_url": "https://sentence.third.test/v1",
                "api_key": "",
                "model": "sentence-third",
            },
            "timeout_seconds": 45,
            "clear_api_key": True,
        },
    )
    assert top_level_clear.status_code == 200
    raw = config.load_config(web_env.config_path)
    assert raw["sentence_model"]["api_key"] == ""
    assert raw["vision_model"]["api_key"] == vision_key
    assert config.get_sentence_model_config(web_env.config_path) == vision_only

    # 显式清空 vision key 也是允许的；随后回退到的 Vision 也自然无 Key。
    cleared_vision = client.put(
        "/api/settings/models",
        json={
            "vision_model": {
                "base_url": vision_base_url,
                "api_key": "",
                "model": vision_model,
                "clear_api_key": True,
            },
            "sentence_model": {"base_url": "", "api_key": "", "model": ""},
            "timeout_seconds": 45,
        },
    )
    assert cleared_vision.status_code == 200
    assert cleared_vision.json()["models"]["vision_model"]["has_api_key"] is False
    assert config.load_config(web_env.config_path)["vision_model"]["api_key"] == ""


def test_settings_app_update_and_validation(web_env: WebEnv) -> None:
    client = web_env.client
    updated = client.put(
        "/api/settings/app",
        json={
            "interval": 30,
            "unit": "秒",
            "corner": "左上角",
            "stubborn_threshold": 5,
        },
    )
    assert updated.status_code == 200
    assert updated.json()["app_settings"] == {
        "interval": 30,
        "unit": "秒",
        "corner": "左上角",
        "stubborn_threshold": 5,
    }
    assert client.get("/api/settings").json()["app_settings"] == updated.json()["app_settings"]

    partial = client.put("/api/settings/app", json={"corner": "右上角"})
    assert partial.status_code == 200
    assert partial.json()["app_settings"]["corner"] == "右上角"
    assert partial.json()["app_settings"]["interval"] == 30

    before = client.get("/api/settings").json()["app_settings"]
    for invalid_payload in (
        {"interval": 0},
        {"interval": 86401},
        {"unit": "小时"},
        {"corner": "正中间"},
        {"stubborn_threshold": 0},
        {"interval": 20, "unit": "小时"},
    ):
        response = client.put("/api/settings/app", json=invalid_payload)
        assert response.status_code == 422, invalid_payload
        assert "请求参数校验失败" in response.json()["detail"]
    assert client.get("/api/settings").json()["app_settings"] == before


def test_settings_auto_start_can_be_read_and_toggled_without_real_registry(
    web_env: WebEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows 开机自启接口仅在 Windows 上可用")
    client = web_env.client
    state = {"enabled": False, "writes": []}

    def fake_startup_enabled() -> bool:
        return state["enabled"]

    def fake_set_startup(enabled: bool) -> None:
        state["writes"].append(enabled)
        state["enabled"] = bool(enabled)

    monkeypatch.setattr(server.win_utils, "startup_enabled", fake_startup_enabled)
    monkeypatch.setattr(server.win_utils, "set_startup", fake_set_startup)

    initial = client.get("/api/settings")
    assert initial.status_code == 200
    assert initial.json()["auto_start"] is False
    assert initial.json()["auto_start_supported"] is True
    assert state["writes"] == []

    enabled = client.put("/api/settings/startup", json={"enabled": True})
    assert enabled.status_code == 200
    assert enabled.json()["auto_start"] is True
    assert enabled.json()["auto_start_supported"] is True
    assert state == {"enabled": True, "writes": [True]}
    assert client.get("/api/settings").json()["auto_start"] is True

    disabled = client.put("/api/settings/startup", json={"enabled": False})
    assert disabled.status_code == 200
    assert disabled.json()["auto_start"] is False
    assert state == {"enabled": False, "writes": [True, False]}
    assert client.get("/api/settings").json()["auto_start"] is False


def test_settings_auto_start_write_failure_returns_clear_error(
    web_env: WebEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows 开机自启接口仅在 Windows 上可用")
    client = web_env.client
    monkeypatch.setattr(server.win_utils, "startup_enabled", lambda: False)

    def failing_set_startup(enabled: bool) -> None:
        raise OSError("注册表访问被拒绝")

    monkeypatch.setattr(server.win_utils, "set_startup", failing_set_startup)
    response = client.put("/api/settings/startup", json={"enabled": True})
    assert response.status_code == 500
    assert "设置开机自启失败" in response.json()["detail"]
    assert "注册表访问被拒绝" in response.json()["detail"]
    assert client.get("/api/settings").json()["auto_start"] is False


def test_settings_test_model_uses_saved_keys_and_sentence_fallback(
    web_env: WebEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = web_env.client
    vision_key, vision_base_url, vision_model = _configure_two_models(client)
    probe = MagicMock(
        return_value={"ok": True, "message": "连接成功：OK", "latency_ms": 12}
    )
    monkeypatch.setattr(server.llm_client, "test_model_connection", probe)

    first = client.post(
        "/api/settings/test-model",
        json={
            "role": "vision",
            "base_url": "https://form.override.test/v1",
            "api_key": "",
            "model": "form-override-model",
            "timeout_seconds": 12,
        },
    )
    assert first.status_code == 200
    assert first.json() == {"ok": True, "message": "连接成功：OK", "latency_ms": 12}
    probe.assert_called_once_with(
        {
            "base_url": "https://form.override.test/v1",
            "api_key": vision_key,
            "model": "form-override-model",
        },
        12.0,
    )

    # 表单句子模型全空：使用已保存的有效 sentence 配置（这里是 vision 回退）。
    cleared = client.put(
        "/api/settings/models",
        json={
            "vision_model": {
                "base_url": vision_base_url,
                "api_key": "",
                "model": vision_model,
            },
            "sentence_model": {"base_url": "", "api_key": "", "model": ""},
            "timeout_seconds": 60,
        },
    )
    assert cleared.status_code == 200
    probe.reset_mock()
    second = client.post(
        "/api/settings/test-model",
        json={"role": "sentence", "base_url": "", "api_key": "", "model": ""},
    )
    assert second.status_code == 200
    probe.assert_called_once_with(
        {
            "base_url": vision_base_url,
            "api_key": vision_key,
            "model": vision_model,
        },
        15.0,
    )

    # 表单里新输入的 Key 优先于已保存值；连接失败直接回传 ok=False，不抛 500。
    probe.reset_mock()
    probe.return_value = {
        "ok": False,
        "message": "连接失败：鉴权失败",
        "latency_ms": 9,
    }
    third = client.post(
        "/api/settings/test-model",
        json={
            "role": "vision",
            "base_url": "",
            "api_key": "sk-form-entered-key",
            "model": "",
            "timeout_seconds": 8,
        },
    )
    assert third.status_code == 200
    assert third.json()["ok"] is False
    assert "鉴权失败" in third.json()["message"]
    probe.assert_called_once_with(
        {
            "base_url": vision_base_url,
            "api_key": "sk-form-entered-key",
            "model": vision_model,
        },
        8.0,
    )


def test_model_settings_validation_error_never_echoes_submitted_api_key(
    web_env: WebEnv,
) -> None:
    client = web_env.client
    sentinel = "sk-super-secret-sentinel-should-never-echo"
    response = client.put(
        "/api/settings/models",
        json={
            "vision_model": {
                "base_url": "https://vision.example.test/v1",
                "api_key": sentinel,
                "model": "vision-model",
            },
            "sentence_model": {"base_url": "", "api_key": "", "model": ""},
            "timeout_seconds": 0,
        },
    )
    assert response.status_code == 422
    assert sentinel not in response.text
    assert "请求参数校验失败" in response.json()["detail"]


# ---------------------------------------------------------------------------
# 启动脚本
# ---------------------------------------------------------------------------


def test_run_web_port_and_browser_timer(monkeypatch: pytest.MonkeyPatch) -> None:
    runs: list[dict[str, object]] = []
    opened: list[str] = []
    timers: list[object] = []

    class FakeTimer:
        def __init__(self, interval: float, function: object, args: tuple = ()) -> None:
            self.interval = interval
            self.function = function
            self.args = args
            self.daemon = False
            self.started = False
            self.cancelled = False
            timers.append(self)

        def start(self) -> None:
            self.started = True
            self.function(*self.args)

        def cancel(self) -> None:
            self.cancelled = True

    monkeypatch.setattr(run_web.threading, "Timer", FakeTimer)
    monkeypatch.setattr(run_web.webbrowser, "open", lambda url: opened.append(url))
    monkeypatch.setattr(
        run_web.uvicorn,
        "run",
        lambda application, host, port: runs.append(
            {"application": application, "host": host, "port": port}
        ),
    )

    run_web.main(["--port", "9001"])

    assert len(runs) == 1
    assert runs[0]["application"] is server.app
    assert runs[0]["host"] == "127.0.0.1"
    assert runs[0]["port"] == 9001
    assert len(timers) == 1
    assert timers[0].interval == 1.0
    assert timers[0].daemon is True
    assert timers[0].started is True
    assert timers[0].cancelled is True
    assert opened == ["http://127.0.0.1:9001"]

    runs.clear()
    opened.clear()
    timers.clear()
    run_web.main(["--no-browser", "--port", "9012"])
    assert runs[0]["port"] == 9012
    assert timers == []
    assert opened == []

    assert run_web.build_parser().parse_args([]).port == 8765

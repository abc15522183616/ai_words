from __future__ import annotations

import threading
from pathlib import Path

import pytest

from core import llm_client
from desktop import popup_app, win_utils


# ---------------------------------------------------------------------------
# 高亮例句解析
# ---------------------------------------------------------------------------


def test_parse_highlighted_sentence_single_marker_and_phrase() -> None:
    assert popup_app.parse_highlighted_sentence(
        "He [[clung]] to old habits."
    ) == [
        ("He ", False),
        ("clung", True),
        (" to old habits.", False),
    ]
    assert popup_app.parse_highlighted_sentence(
        "We should [[account for]] every cost."
    ) == [
        ("We should ", False),
        ("account for", True),
        (" every cost.", False),
    ]


def test_parse_highlighted_sentence_multiple_markers() -> None:
    assert popup_app.parse_highlighted_sentence(
        "A [[first]] word, then [[second]]."
    ) == [
        ("A ", False),
        ("first", True),
        (" word, then ", False),
        ("second", True),
        (".", False),
    ]


def test_parse_highlighted_sentence_falls_back_for_plain_or_unmatched_text() -> None:
    assert popup_app.parse_highlighted_sentence("Plain sentence.") == [
        ("Plain sentence.", False)
    ]
    assert popup_app.parse_highlighted_sentence(
        "Broken [[marker stays plain."
    ) == [("Broken [[marker stays plain.", False)]
    assert popup_app.parse_highlighted_sentence("") == []
    assert popup_app.parse_highlighted_sentence("[[only target]]") == [
        ("only target", True)
    ]

    with pytest.raises(TypeError):
        popup_app.parse_highlighted_sentence(None)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# 卡片模式决策
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "expected_mode", "expected_retry"),
    [
        (
            {"is_stubborn": 0, "sentence_status": "ready", "example_sentence": "An [[apple]] a day."},
            popup_app.CARD_MODE_WORD,
            False,
        ),
        (
            {"is_stubborn": 0, "sentence_status": "failed", "example_sentence": ""},
            popup_app.CARD_MODE_WORD,
            False,
        ),
        (
            {"is_stubborn": 1, "sentence_status": "ready", "example_sentence": "An [[apple]] a day."},
            popup_app.CARD_MODE_CONTEXT,
            False,
        ),
        (
            {"is_stubborn": 1, "sentence_status": "pending", "example_sentence": ""},
            popup_app.CARD_MODE_WORD,
            False,
        ),
        (
            {"is_stubborn": 1, "sentence_status": "pending", "example_sentence": "Old [[apple]] sentence."},
            popup_app.CARD_MODE_WORD,
            False,
        ),
        (
            {"is_stubborn": 1, "sentence_status": "failed", "example_sentence": ""},
            popup_app.CARD_MODE_WORD,
            True,
        ),
        (
            {"is_stubborn": 1, "sentence_status": "failed", "example_sentence": "Old [[apple]] sentence."},
            popup_app.CARD_MODE_WORD,
            True,
        ),
        (
            {"is_stubborn": 1, "sentence_status": "none", "example_sentence": ""},
            popup_app.CARD_MODE_WORD,
            True,
        ),
        (
            {"is_stubborn": 1, "sentence_status": "ready", "example_sentence": "   "},
            popup_app.CARD_MODE_WORD,
            False,
        ),
    ],
)
def test_card_mode_decision(
    overrides: dict, expected_mode: str, expected_retry: bool
) -> None:
    word = {
        "word_key": "apple",
        "word": "apple",
        "meaning": "苹果",
        "is_stubborn": 0,
        "sentence_status": "none",
        "example_sentence": "",
        **overrides,
    }

    decision = popup_app.decide_card_mode(word)

    assert isinstance(decision, popup_app.CardModeDecision)
    assert decision.mode == expected_mode
    assert decision.retry_sentence is expected_retry


# ---------------------------------------------------------------------------
# 后台造句调度器
# ---------------------------------------------------------------------------


def test_scheduler_deduplicates_concurrent_requests_and_releases_key() -> None:
    started = threading.Event()
    release = threading.Event()
    calls: list[str] = []

    def generator(word_key: str) -> None:
        calls.append(word_key)
        started.set()
        if not release.wait(timeout=3):
            raise AssertionError("测试生成器等待超时")

    scheduler = popup_app.SentenceGenerationScheduler(generator=generator)
    try:
        assert scheduler.schedule("apple") is True
        assert started.wait(timeout=2)
        assert scheduler.is_generating("apple") is True
        assert "apple" in scheduler.generating_keys

        # 同词（包括大小写与两端空白变体）在生成期间只允许一个请求。
        assert scheduler.schedule("apple") is False
        assert scheduler.schedule("  APPLE  ") is False
        assert calls == ["apple"]

        release.set()
        assert scheduler.wait_for_idle(timeout=2) is True
        assert scheduler.generating_keys == set()
        assert scheduler.is_generating("apple") is False

        # 上一轮结束后锁会释放，下一次触发可以正常启动。
        assert scheduler.schedule("Apple") is True
        assert scheduler.wait_for_idle(timeout=2) is True
        assert calls == ["apple", "apple"]
    finally:
        release.set()
        scheduler.wait_for_idle(timeout=2)


def test_scheduler_isolates_generator_exceptions_and_unlocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called = threading.Event()
    calls: list[str] = []
    uncaught: list[BaseException | None] = []

    def failing_generator(word_key: str) -> None:
        calls.append(word_key)
        called.set()
        raise RuntimeError("offline or invalid API key")

    monkeypatch.setattr(
        threading, "excepthook", lambda args: uncaught.append(args.exc_value)
    )
    scheduler = popup_app.SentenceGenerationScheduler(generator=failing_generator)

    assert scheduler.schedule("broken") is True
    assert called.wait(timeout=2)
    assert scheduler.wait_for_idle(timeout=2) is True

    assert calls == ["broken"]
    assert uncaught == []
    assert scheduler.generating_keys == set()
    assert scheduler.is_generating("broken") is False

    # 异常后必须在 finally 中移除 key，否则该词会永久无法重试。
    assert scheduler.schedule("broken") is True
    assert scheduler.wait_for_idle(timeout=2) is True
    assert calls == ["broken", "broken"]


def test_scheduler_default_generator_is_lazy_and_uses_llm_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    done = threading.Event()
    calls: list[str] = []

    def fake_generate(word_key: str) -> None:
        calls.append(word_key)
        done.set()

    # 先创建调度器，再替换函数：只有真正运行后台线程时才延迟导入并调用。
    scheduler = popup_app.SentenceGenerationScheduler()
    monkeypatch.setattr(llm_client, "generate_sentence_for_word", fake_generate)

    assert scheduler.schedule("Ubiquitous") is True
    assert done.wait(timeout=2)
    assert scheduler.wait_for_idle(timeout=2) is True
    assert calls == ["ubiquitous"]


# ---------------------------------------------------------------------------
# Windows 辅助函数（纯参数/路径部分；不修改真实注册表）
# ---------------------------------------------------------------------------


def test_startup_command_prefers_pythonw_and_points_to_root_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    python = tmp_path / "python.exe"
    pythonw = tmp_path / "pythonw.exe"
    script = tmp_path / "背单词.pyw"
    python.write_bytes(b"")
    pythonw.write_bytes(b"")
    script.write_bytes(b"")
    monkeypatch.setattr(win_utils, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(win_utils.sys, "executable", str(python))

    command = win_utils.startup_command()
    assert str(pythonw) in command
    assert str(script) in command
    assert command.endswith("--login")
    assert win_utils._startup_command_is_ours(command) is True

    pythonw.unlink()
    fallback = win_utils.startup_command()
    assert str(python) in fallback
    assert "pythonw.exe" not in fallback
    assert fallback.endswith("--login")


def test_win_utils_keeps_single_instance_mutex_name() -> None:
    assert win_utils.MUTEX_NAME == r"Local\VocabularyReminderTk"
    assert 0 <= win_utils.boot_quiet_left() <= 300

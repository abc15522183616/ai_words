from __future__ import annotations

import threading
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import llm_client
from desktop import embedded_web, popup_app, win_utils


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


# ---------------------------------------------------------------------------
# V1.1 内嵌 Web 服务
# ---------------------------------------------------------------------------


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_embedded_web_reuses_listening_port_without_starting_uvicorn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    # 不启动 accept 线程的测试监听器需要留足 backlog，供 start() 与 is_ready() 各探测一次。
    listener.listen(16)
    port = int(listener.getsockname()[1])

    def unexpected(*args: object, **kwargs: object) -> None:
        raise AssertionError("端口已监听时不应构造新的 uvicorn Config/Server")

    monkeypatch.setitem(
        sys.modules, "uvicorn", SimpleNamespace(Config=unexpected, Server=unexpected)
    )
    web = embedded_web.EmbeddedWebServer(
        app=object(), port=port, probe_timeout=0.1
    )
    try:
        assert web.start() is True
        assert web.state == "reused"
        assert web.reused is True
        assert web.is_ready() is True
        assert "复用" in web.message
        assert web._thread is None
        assert web._server is None
    finally:
        web.stop()
        listener.close()


def test_embedded_web_config_without_stdout_stderr_and_graceful_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = _free_tcp_port()
    configs: list[object] = []
    servers: list[object] = []
    thread_info: dict[str, object] = {}

    class FakeConfig:
        def __init__(self, app: object, **kwargs: object) -> None:
            self.app = app
            self.kwargs = kwargs
            configs.append(self)

    class FakeServer:
        def __init__(self, config: object) -> None:
            self.config = config
            self.should_exit = False
            self.started = threading.Event()
            self.thread: threading.Thread | None = None
            servers.append(self)

        def install_signal_handlers(self) -> None:
            raise AssertionError("install_signal_handlers 必须在 start() 中被无操作函数覆盖")

        def run(self) -> None:
            self.thread = threading.current_thread()
            thread_info["daemon"] = self.thread.daemon
            thread_info["name"] = self.thread.name
            self.started.set()
            while not self.should_exit:
                time.sleep(0.005)

    monkeypatch.setitem(
        sys.modules,
        "uvicorn",
        SimpleNamespace(Config=FakeConfig, Server=FakeServer),
    )
    app_sentinel = object()
    web = embedded_web.EmbeddedWebServer(
        app=app_sentinel,
        port=port,
        probe_timeout=0.05,
        startup_timeout=0.2,
        join_timeout=1.0,
    )
    try:
        with monkeypatch.context() as patch:
            patch.setattr(sys, "stdout", None)
            patch.setattr(sys, "stderr", None)
            assert web.start() is True
            assert len(servers) == 1
            fake_server = servers[0]
            assert isinstance(fake_server, FakeServer)
            assert fake_server.started.wait(timeout=1.0)
            # 实例属性覆盖了 Uvicorn 默认的信号注册实现。
            assert fake_server.install_signal_handlers() is None
            assert fake_server.should_exit is False
            web.stop()

        assert thread_info["daemon"] is True
        assert thread_info["name"] == "embedded-vocabulary-web"
        assert fake_server.should_exit is True
        assert web.state == "stopped"
        assert len(configs) == 1
        fake_config = configs[0]
        assert isinstance(fake_config, FakeConfig)
        assert fake_config.app is app_sentinel
        assert fake_config.kwargs == {
            "host": "127.0.0.1",
            "port": port,
            "log_config": None,
        }
        assert web.wait_until_ready(timeout=0.01) is False
    finally:
        web.stop()


def test_embedded_web_degrades_when_uvicorn_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = _free_tcp_port()
    monkeypatch.setitem(sys.modules, "uvicorn", None)
    web = embedded_web.EmbeddedWebServer(
        app=object(), port=port, probe_timeout=0.05
    )

    assert web.start() is False
    assert web.state == "unavailable"
    assert "fastapi/uvicorn" in web.message
    assert web.error is not None
    assert web.is_ready() is False
    assert web.wait_until_ready(timeout=0.01) is False
    web.stop()


# ---------------------------------------------------------------------------
# 单入口启动、浏览器唤起与自动打开
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("extra_args", "should_open"),
    [([], True), (["--login"], False), (["--no-browser"], False)],
)
def test_second_launch_uses_mutex_without_tk(
    monkeypatch: pytest.MonkeyPatch, extra_args: list[str], should_open: bool
) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows 单实例启动流程仅在 Windows 上测试")
    opened: list[str] = []
    monkeypatch.setattr(popup_app.sys, "argv", ["背单词.pyw", *extra_args])
    monkeypatch.setattr(
        popup_app.win_utils, "acquire_single_instance_mutex", lambda: None
    )
    monkeypatch.setattr(popup_app.webbrowser, "open", lambda url: opened.append(url))

    def should_not_be_called(*args: object, **kwargs: object) -> None:
        raise AssertionError("已有实例时不应创建 Tk 窗口、弹窗或释放未持有的互斥锁")

    monkeypatch.setattr(popup_app.tk, "Tk", should_not_be_called)
    monkeypatch.setattr(popup_app.messagebox, "showinfo", should_not_be_called)
    monkeypatch.setattr(popup_app.messagebox, "showerror", should_not_be_called)
    monkeypatch.setattr(
        popup_app.win_utils, "release_single_instance_mutex", should_not_be_called
    )

    popup_app.main()

    assert opened == ([popup_app.WEB_URL] if should_open else [])


def test_open_browser_when_ready_waits_then_opens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[str] = []
    monkeypatch.setattr(popup_app.webbrowser, "open", lambda url: opened.append(url))

    class ReadyServer:
        url = "http://127.0.0.1:9999"

        def __init__(self, ready: bool) -> None:
            self.ready = ready
            self.timeout: float | None = None

        def wait_until_ready(self, timeout: float | None = None) -> bool:
            self.timeout = timeout
            return self.ready

    ready = ReadyServer(True)
    assert popup_app._open_browser_when_ready(ready, timeout=1.5) is True
    assert ready.timeout == 1.5
    assert opened == [ready.url]

    not_ready = ReadyServer(False)
    assert popup_app._open_browser_when_ready(not_ready, timeout=1.5) is False
    assert opened == [ready.url]


def test_open_web_workbench_starts_service_lazily_before_opening_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[str] = []
    monkeypatch.setattr(popup_app.webbrowser, "open", lambda url: opened.append(url))

    class LazyServer:
        url = "http://127.0.0.1:8765"
        message = "本地 Web 工作台已就绪"

        def __init__(self) -> None:
            self.started = False
            self.ready = False
            self.wait_timeout: float | None = None

        def is_ready(self) -> bool:
            return self.ready

        def start(self) -> bool:
            self.started = True
            return True

        def wait_until_ready(self, timeout: float | None = None) -> bool:
            self.wait_timeout = timeout
            self.ready = True
            return True

    server = LazyServer()
    stub = SimpleNamespace(web_server=server, web_status="", root=None)
    popup_app.App.open_web_workbench(stub)

    assert server.started is True
    assert server.wait_timeout == popup_app.WEB_MANUAL_WAIT_SECONDS
    assert opened == [server.url]
    assert stub.web_status == server.message


@pytest.mark.parametrize(
    ("extra_args", "expect_thread", "expect_deiconify"),
    [
        ([], True, True),
        (["--no-browser"], False, True),
        (["--login"], False, False),
    ],
)
def test_primary_launch_auto_browser_rules(
    monkeypatch: pytest.MonkeyPatch,
    extra_args: list[str],
    expect_thread: bool,
    expect_deiconify: bool,
) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows 启动流程仅在 Windows 上测试")
    events: dict[str, object] = {}
    sentinel_server = object()
    releases: list[int | None] = []

    class FakeRoot:
        def withdraw(self) -> None:
            events["withdrawn"] = True

        def deiconify(self) -> None:
            events["deiconified"] = True

        def mainloop(self) -> None:
            events["mainloop"] = True

    class FakeApp:
        def __init__(self, root: FakeRoot, login: bool = False) -> None:
            events["app_login"] = login
            self.web_server = sentinel_server

    class FakeThread:
        def __init__(
            self,
            target: object = None,
            args: tuple = (),
            name: str | None = None,
            daemon: bool = False,
            **kwargs: object,
        ) -> None:
            events["thread"] = self
            self.target = target
            self.args = args
            self.name = name
            self.daemon = daemon
            self.started = False

        def start(self) -> None:
            self.started = True

    monkeypatch.setattr(popup_app.sys, "argv", ["背单词.pyw", *extra_args])
    monkeypatch.setattr(popup_app.tk, "Tk", FakeRoot)
    monkeypatch.setattr(popup_app.db, "init_db", lambda: events.update(db=True))
    monkeypatch.setattr(popup_app, "App", FakeApp)
    monkeypatch.setattr(popup_app.threading, "Thread", FakeThread)
    monkeypatch.setattr(
        popup_app.win_utils, "acquire_single_instance_mutex", lambda: 4321
    )
    monkeypatch.setattr(
        popup_app.win_utils,
        "release_single_instance_mutex",
        lambda handle: releases.append(handle),
    )

    popup_app.main()

    assert events["withdrawn"] is True
    assert events["db"] is True
    assert events["mainloop"] is True
    assert events["app_login"] is ("--login" in extra_args)
    assert events.get("deiconified", False) is expect_deiconify
    assert releases == [4321]
    if expect_thread:
        thread = events["thread"]
        assert isinstance(thread, FakeThread)
        assert thread.started is True
        assert thread.daemon is True
        assert thread.target is popup_app._open_browser_when_ready
        assert thread.args == (sentinel_server,)
    else:
        assert "thread" not in events


# ---------------------------------------------------------------------------
# 桌面快捷方式、同步自启与 VBS 入口
# ---------------------------------------------------------------------------


def test_create_desktop_shortcut_uses_wscript_shell_and_pythonw(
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
    fake_shortcut = tmp_path / "Desktop" / "词境.lnk"
    captured: dict[str, object] = {}

    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        captured["command"] = command
        captured["kwargs"] = kwargs
        return subprocess.CompletedProcess(
            command, 0, stdout=f"{fake_shortcut}\n", stderr=""
        )

    monkeypatch.setattr(win_utils.subprocess, "run", fake_run)

    result = win_utils.create_desktop_shortcut()

    assert result == fake_shortcut
    command = captured["command"]
    assert isinstance(command, list)
    assert "powershell" in str(command[0]).casefold()
    script_text = "\n".join(command)
    assert "WScript.Shell" in script_text
    assert "CreateShortcut" in script_text
    assert ".Save()" in script_text
    env = captured["kwargs"]["env"]
    assert env["VOCAB_SHORTCUT_NAME"] == "词境"
    assert env["VOCAB_SHORTCUT_TARGET"] == str(pythonw)
    assert env["VOCAB_SHORTCUT_ARGUMENTS"] == subprocess.list2cmdline([str(script)])
    assert env["VOCAB_SHORTCUT_WORKDIR"] == str(tmp_path)
    assert captured["kwargs"]["encoding"] == "utf-8"
    assert captured["kwargs"]["check"] is False


def test_create_desktop_shortcut_reports_powershell_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(command: list[str], **kwargs: object) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(
            command, 1, stdout="", stderr="访问被拒绝"
        )

    monkeypatch.setattr(win_utils.subprocess, "run", fake_run)

    with pytest.raises(OSError) as excinfo:
        win_utils.create_desktop_shortcut()
    assert "创建桌面快捷方式失败" in str(excinfo.value)
    assert "访问被拒绝" in str(excinfo.value)


def test_sync_startup_state_updates_checkbox_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if sys.platform != "win32":
        pytest.skip("Windows 自启状态同步仅在 Windows 上测试")

    class FakeVar:
        def __init__(self, value: bool) -> None:
            self.value = value

        def get(self) -> bool:
            return self.value

        def set(self, value: bool) -> None:
            self.value = value

    stub = SimpleNamespace(startup=FakeVar(False))
    monkeypatch.setattr(win_utils, "startup_enabled", lambda: True)
    popup_app.App._sync_startup_state(stub)
    assert stub.startup.get() is True
    monkeypatch.setattr(win_utils, "startup_enabled", lambda: False)
    popup_app.App._sync_startup_state(stub)
    assert stub.startup.get() is False


def test_vbs_launcher_is_ascii_and_uses_pyw_with_absolute_root_script() -> None:
    launcher = Path(__file__).resolve().parents[1] / "启动词境.vbs"
    raw = launcher.read_bytes()
    text = raw.decode("ascii")

    assert "WScript.Shell" in text
    assert "GetParentFolderName(WScript.ScriptFullName)" in text
    assert "ChrW(&H80CC) & ChrW(&H5355) & ChrW(&H8BCD)" in text
    assert 'command = "pyw -3 " & Chr(34) & scriptPath & Chr(34)' in text
    assert "shell.Run command, 0, False" in text
    assert "CurrentDirectory = baseDir" in text

"""Windows 定时背单词弹窗：SQLite 数据源、语境卡片与后台造句。"""

from __future__ import annotations

import ctypes
import math
import re
import sqlite3
import sys
import threading
import time
import tkinter as tk
import webbrowser
from collections.abc import Callable, Mapping
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any

from core import db

from . import win_utils
from .embedded_web import EmbeddedWebServer

CARD_BG = "#f3f7f5"
WORD_COLOR = "#174237"
MEANING_COLOR = "#25483e"
SOFT_COLOR = "#496659"
ACCENT_COLOR = "#0b6b5c"
FONT_FAMILY = "Microsoft YaHei UI"
CORNERS = ("左上角", "右上角", "左下角", "右下角")
DEFAULT_CORNER = "右下角"
WEB_URL = "http://127.0.0.1:8765"
SENTENCE_TEXT_WIDTH_CHARS = 40
TARGET_TAG = "target_word"
HOLD_REPEAT_GUARD_SECONDS = 0.5
REFRESH_INTERVAL_MS = 2000
WEB_READY_WAIT_SECONDS = 10.0
WEB_MANUAL_WAIT_SECONDS = 6.0

CARD_MODE_WORD = "word"
CARD_MODE_CONTEXT = "context"

_TARGET_MARKER_RE = re.compile(r"\[\[([^\[\]]+)\]\]")


@dataclass(frozen=True)
class CardModeDecision:
    """本次卡片的展示模式和是否需要后台补造句。"""

    mode: str
    retry_sentence: bool = False


def parse_highlighted_sentence(sentence: str) -> list[tuple[str, bool]]:
    """把 ``[[目标词]]`` 拆成安全的 ``(文本, 是否高亮)`` 片段。

    无标记（包括括号不成对）时整句作为普通文本兜底；不会抛出正则或格式异常。
    """

    if not isinstance(sentence, str):
        raise TypeError("sentence 必须是字符串")
    if not sentence:
        return []

    parts: list[tuple[str, bool]] = []
    cursor = 0
    for match in _TARGET_MARKER_RE.finditer(sentence):
        if match.start() > cursor:
            parts.append((sentence[cursor : match.start()], False))
        target = match.group(1)
        if target:
            parts.append((target, True))
        cursor = match.end()
    if cursor < len(sentence):
        parts.append((sentence[cursor:], False))
    return parts


def decide_card_mode(word: Mapping[str, Any]) -> CardModeDecision:
    """仅凭词条记录决定语境卡片、普通单词卡片与后台补造句动作。"""

    stubborn = word.get("is_stubborn", 0) == 1
    status = str(word.get("sentence_status") or "none").strip().lower()
    sentence = str(word.get("example_sentence") or "").strip()

    if stubborn and status == "ready" and sentence:
        return CardModeDecision(CARD_MODE_CONTEXT, retry_sentence=False)

    # 只有已经有明确成功例句的顽固词才进入语境模式；其余一律安全降级为普通卡片。
    retry_sentence = stubborn and status in {"none", "failed"}
    return CardModeDecision(CARD_MODE_WORD, retry_sentence=retry_sentence)


def _generate_sentence_lazily(word_key: str) -> Any:
    """在后台线程内才导入 LLM 客户端，保证离线背词不依赖网络环境。"""

    from core.llm_client import generate_sentence_for_word

    return generate_sentence_for_word(word_key)


class SentenceGenerationScheduler:
    """带锁的 daemon 造句调度器：同一个词并发触发时最多只有一个请求在跑。"""

    def __init__(self, generator: Callable[[str], Any] | None = None) -> None:
        self._generator = generator or _generate_sentence_lazily
        self._lock = threading.Lock()
        self._condition = threading.Condition(self._lock)
        self.generating_keys: set[str] = set()

    @staticmethod
    def _normalise_key(word_key: str) -> str:
        return str(word_key).strip().casefold()

    def is_generating(self, word_key: str) -> bool:
        key = self._normalise_key(word_key)
        with self._lock:
            return key in self.generating_keys

    def schedule(self, word_key: str) -> bool:
        """非阻塞地安排造句；同一词正在生成时返回 False 且不重复启动线程。"""

        key = self._normalise_key(word_key)
        if not key:
            return False
        with self._lock:
            if key in self.generating_keys:
                return False
            self.generating_keys.add(key)
        try:
            worker = threading.Thread(
                target=self._run_generation,
                args=(key,),
                name=f"vocabulary-sentence-{key[:24]}",
                daemon=True,
            )
            worker.start()
        except Exception:
            with self._condition:
                self.generating_keys.discard(key)
                self._condition.notify_all()
            return False
        return True

    def _run_generation(self, key: str) -> None:
        try:
            self._generator(key)
        except Exception:
            # 造句是后台增强能力：断网、无 Key、解析失败都不能影响离线背词。
            pass
        finally:
            with self._condition:
                self.generating_keys.discard(key)
                self._condition.notify_all()

    def wait_for_idle(self, timeout: float | None = None) -> bool:
        """等待当前所有后台造句结束，供测试与优雅收尾使用。"""

        with self._condition:
            return self._condition.wait_for(
                lambda: not self.generating_keys, timeout=timeout
            )


def _choice_from_keysym(keysym: str) -> int | None:
    if keysym in ("1", "KP_1"):
        return 1
    if keysym in ("2", "KP_2"):
        return 2
    return None


class App:
    """原版弹窗主面板升级版；数据读写全部经由 ``core.db``。"""

    def __init__(
        self,
        root: tk.Tk,
        db_path: str | Path | None = None,
        login: bool = False,
        scheduler: SentenceGenerationScheduler | None = None,
        web_server: EmbeddedWebServer | None = None,
    ) -> None:
        self.root = root
        self.db_path = db_path
        self.scheduler = scheduler or SentenceGenerationScheduler()
        self.web_server = web_server if web_server is not None else EmbeddedWebServer()
        self.web_status = ""
        self._closing = False
        self.running = False
        self.timer: str | None = None
        self._periodic_job: str | None = None
        self.card: tk.Toplevel | None = None
        self.key: str | None = None
        self.seconds = 300
        self.deadline = 0.0
        self.ready = 0.0
        self.revealed = False
        self.mode = CARD_MODE_WORD
        self.retry_sentence = False
        self.held: set[int] = set()
        self.words_by_key: dict[str, dict[str, Any]] = {}
        self._last_table_signature: object = None
        self._last_focus_refresh = 0.0
        self.meaning: tk.Label | None = None
        self.detail_frame: tk.Frame | None = None
        self.sentence_text: tk.Text | None = None

        self.quiet_until = time.monotonic() + (
            300 if login else win_utils.boot_quiet_left()
        )
        settings = db.get_settings(db_path=self.db_path)
        self._known_settings = dict(settings)
        self.seconds = self._seconds_from_settings(settings)

        root.title("定时背单词")
        root.minsize(740, 480)
        self._build_ui(settings)
        self.refresh()
        self.root.bind("<FocusIn>", self._on_focus_in, add="+")
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._periodic_job = self.root.after(
            REFRESH_INTERVAL_MS, self._periodic_refresh
        )
        self._start_embedded_web()

        if login:
            root.iconify()
            self.toggle()

    # ------------------------------------------------------------------
    # 主面板
    # ------------------------------------------------------------------

    def _build_ui(self, settings: dict[str, Any]) -> None:
        box = ttk.Frame(self.root, padding=20)
        box.pack(fill="both", expand=True)

        header = ttk.Frame(box)
        header.pack(fill="x")
        ttk.Label(
            header, text="定时背单词", font=("Microsoft YaHei UI", 18, "bold")
        ).pack(side="left")
        self.web_btn = ttk.Button(
            header, text="打开 Web 工作台", command=self.open_web_workbench
        )
        self.web_btn.pack(side="right")
        self.shortcut_btn = ttk.Button(
            header,
            text="创建桌面快捷方式",
            command=self.create_desktop_shortcut,
        )
        self.shortcut_btn.pack(side="right", padx=(0, 6))

        controls = ttk.Frame(box)
        controls.pack(fill="x", pady=(14, 8))
        ttk.Label(controls, text="每隔").pack(side="left")
        self.amount = tk.StringVar(value=str(settings["interval"]))
        self.entry = ttk.Entry(controls, width=7, textvariable=self.amount)
        self.entry.pack(side="left", padx=5)
        self.unit = ttk.Combobox(
            controls, state="readonly", values=("分钟", "秒"), width=5
        )
        self.unit.set(settings["unit"])
        self.unit.pack(side="left")
        self.switch = ttk.Button(controls, text="开始运行", command=self.toggle)
        self.switch.pack(side="left", padx=8)
        self.import_btn = ttk.Button(
            controls, text="导入词库", command=self.import_file
        )
        self.import_btn.pack(side="right")

        position = ttk.Frame(box)
        position.pack(fill="x", pady=(0, 8))
        ttk.Label(position, text="弹窗位置").pack(side="left")
        self.position = ttk.Combobox(
            position, state="readonly", values=CORNERS, width=8
        )
        self.position.set(settings["corner"])
        self.position.pack(side="left", padx=5)
        self.position.bind("<<ComboboxSelected>>", self.change_corner)

        self.status = tk.StringVar(value="已暂停")
        ttk.Label(box, textvariable=self.status).pack(anchor="w")

        if sys.platform == "win32":
            self.startup = tk.BooleanVar(value=win_utils.startup_enabled())
            ttk.Checkbutton(
                box,
                text="Windows 登录时自动运行（前 5 分钟免打扰）",
                variable=self.startup,
                command=self.change_startup,
            ).pack(anchor="w", pady=8)

        ttk.Separator(box).pack(fill="x", pady=8)
        self.stats = tk.StringVar()
        ttk.Label(box, textvariable=self.stats).pack(anchor="w", pady=(2, 10))

        filters = ttk.Frame(box)
        filters.pack(fill="x")
        ttk.Label(filters, text="单词记录 · 按错误次数排序").pack(side="left")
        self.only_wrong = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            filters,
            text="只看错词",
            variable=self.only_wrong,
            command=self.refresh,
        ).pack(side="right")

        listing = ttk.Frame(box)
        listing.pack(fill="both", expand=True, pady=5)
        self.table = ttk.Treeview(
            listing,
            columns=("word", "importance", "net_wrong", "accuracy", "stubborn"),
            show="headings",
            selectmode="extended",
            height=7,
        )
        columns = (
            ("word", "单词", 215, "w", True),
            ("importance", "重要度", 70, "center", False),
            ("net_wrong", "净错", 64, "center", False),
            ("accuracy", "错/对", 78, "center", False),
            ("stubborn", "顽固", 64, "center", False),
        )
        for key, name, width, anchor, stretch in columns:
            self.table.heading(key, text=name)
            self.table.column(
                key, width=width, anchor=anchor, stretch=stretch
            )
        scroll = ttk.Scrollbar(
            listing, orient="vertical", command=self.table.yview
        )
        self.table.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.table.pack(side="left", fill="both", expand=True)

        actions = ttk.Frame(box)
        actions.pack(fill="x")
        ttk.Label(actions, text="Ctrl 点选多个，Shift 连选").pack(side="left")
        self.delete_btn = ttk.Button(
            actions,
            text="删除所选词",
            command=self.delete_selected,
            state="disabled",
        )
        self.delete_btn.pack(side="right")
        self.copy_btn = ttk.Button(
            actions, text="复制前 10 个错词", command=self.copy_words
        )
        self.copy_btn.pack(side="right", padx=4)
        self.table.bind("<<TreeviewSelect>>", self.update_word_buttons)
        self.table.bind("<Control-c>", self.copy_words)

    @staticmethod
    def _seconds_from_settings(settings: Mapping[str, Any]) -> int:
        return int(settings["interval"]) * (
            60 if settings["unit"] == "分钟" else 1
        )

    def _start_embedded_web(self) -> bool:
        """启动内嵌 Web 工作台；失败只记录状态，绝不影响桌面端离线背词。"""

        try:
            started = self.web_server.start()
        except Exception as exc:
            self.web_status = f"本地 Web 工作台启动失败：{exc}"
            return False
        self.web_status = self.web_server.message
        return bool(started)

    def _sync_startup_state(self) -> None:
        """让主面板复选框同步 Web 端或其他位置修改过的注册表自启状态。"""

        if sys.platform != "win32" or not hasattr(self, "startup"):
            return
        try:
            enabled = win_utils.startup_enabled()
        except OSError:
            return
        if bool(self.startup.get()) != bool(enabled):
            self.startup.set(bool(enabled))

    def _on_close(self) -> None:
        """主窗口关闭时停止自己的内嵌 Web 服务，并释放 Tk 资源。"""

        if self._closing:
            return
        self._closing = True
        try:
            if self._periodic_job is not None:
                self.root.after_cancel(self._periodic_job)
                self._periodic_job = None
            self.pause()
        finally:
            try:
                self.web_server.stop()
            finally:
                try:
                    self.root.destroy()
                except tk.TclError:
                    pass

    def _sync_settings(self, settings: Mapping[str, Any]) -> None:
        """将最新的共享设置同步到主面板变量；未变化时不覆盖用户正在编辑的输入。"""

        new_settings = dict(settings)
        previous = self._known_settings
        self._known_settings = new_settings
        self.seconds = self._seconds_from_settings(new_settings)
        if new_settings == previous:
            return
        if hasattr(self, "amount"):
            self.amount.set(str(new_settings["interval"]))
            self.unit.set(new_settings["unit"])
            self.position.set(new_settings["corner"])
        if (
            self.card is not None
            and previous.get("corner") != new_settings.get("corner")
        ):
            self.place_card()

    def _reload_settings(self, report_errors: bool = False) -> dict[str, Any] | None:
        try:
            settings = db.get_settings(db_path=self.db_path)
        except (sqlite3.Error, ValueError) as exc:
            self.status.set(f"读取设置失败：{exc}")
            if report_errors:
                messagebox.showerror(
                    "读取设置失败", str(exc), parent=self.card or self.root
                )
            return None
        self._sync_settings(settings)
        return settings

    def refresh(self, report_errors: bool = False) -> bool:
        """从 SQLite 刷新词表、统计与共享设置；数据没变时不重建表格以保留选择。"""

        try:
            settings = db.get_settings(db_path=self.db_path)
            all_rows = db.list_words(db_path=self.db_path)
        except (sqlite3.Error, ValueError) as exc:
            self.status.set(f"读取词库失败：{exc}")
            if report_errors:
                messagebox.showerror(
                    "读取词库失败", str(exc), parent=self.root
                )
            return False

        self._sync_settings(settings)
        self._sync_startup_state()
        self.words_by_key = {
            str(row["word_key"]): row for row in all_rows
        }
        self.stats.set(
            f"总词数  {len(all_rows)}       顽固词  "
            f"{sum(1 for row in all_rows if row['is_stubborn'] == 1)}       "
            f"累计正确  {sum(int(row['correct']) for row in all_rows)}       "
            f"累计错误  {sum(int(row['wrong']) for row in all_rows)}"
        )

        visible = [
            row
            for row in all_rows
            if int(row["wrong"]) > 0 or not self.only_wrong.get()
        ]
        visible.sort(
            key=lambda row: (
                -int(row["wrong"]),
                -(int(row["wrong"]) - int(row["correct"])),
                int(row["correct"]),
                str(row["word"]).casefold(),
            )
        )
        signature = (
            bool(self.only_wrong.get()),
            tuple(
                (
                    row["word_key"],
                    row["word"],
                    int(row["importance"]),
                    int(row["wrong"]),
                    int(row["correct"]),
                    int(row["is_stubborn"]),
                )
                for row in visible
            ),
        )
        if signature != self._last_table_signature:
            self.table.delete(*self.table.get_children())
            for row in visible:
                wrong = int(row["wrong"])
                correct = int(row["correct"])
                self.table.insert(
                    "",
                    "end",
                    iid=str(row["word_key"]),
                    values=(
                        row["word"],
                        int(row["importance"]),
                        wrong - correct,
                        f"{wrong}/{correct}",
                        "★" if row["is_stubborn"] == 1 else "",
                    ),
                )
            self._last_table_signature = signature

        self.update_word_buttons()
        self.switch.configure(
            state="normal" if all_rows or self.running else "disabled"
        )
        if not all_rows and not self.running:
            self.status.set("词库为空，请先导入词库")
        elif (
            not self.running
            and self.status.get() in {"词库为空，请先导入词库"}
        ):
            self.status.set("已暂停")
        elif not self.running and self.status.get().startswith("读取词库失败"):
            self.status.set("已暂停")

        if self.card is not None and self.key not in self.words_by_key:
            self.card.destroy()
            self.card = None
            self.key = None
            self.revealed = False
            if self.running and self.timer is None:
                self.timer = self.root.after(0, self.tick)
        return True

    def _on_focus_in(self, event: tk.Event | None = None) -> None:
        del event
        if self.card is not None:
            return
        now = time.monotonic()
        if now - self._last_focus_refresh < 0.8:
            return
        self._last_focus_refresh = now
        self.refresh()

    def _periodic_refresh(self) -> None:
        if self._closing:
            return
        self.refresh()
        self._periodic_job = self.root.after(
            REFRESH_INTERVAL_MS, self._periodic_refresh
        )

    def update_word_buttons(self, event: tk.Event | None = None) -> None:
        del event
        selected = self.table.selection()
        self.delete_btn.configure(state="normal" if selected else "disabled")
        has_visible_wrong = any(
            int(self.words_by_key.get(key, {}).get("wrong", 0)) > 0
            for key in self.table.get_children()
        )
        self.copy_btn.configure(
            text="复制所选词" if selected else "复制前 10 个错词",
            state="normal" if selected or has_visible_wrong else "disabled",
        )

    def copy_words(self, event: tk.Event | None = None) -> str:
        del event
        words = self.words_by_key
        keys = list(self.table.selection())
        if not keys:
            keys = [
                key
                for key in self.table.get_children()[:10]
                if int(words.get(key, {}).get("wrong", 0)) > 0
            ]
        if keys:
            content = "\n".join(str(words[key]["word"]) for key in keys)
            try:
                self.root.clipboard_clear()
                self.root.clipboard_append(content)
            except tk.TclError:
                self.status.set("复制失败，请稍后重试")
            else:
                self.status.set(f"已复制 {len(keys)} 个词")
        return "break"

    def delete_selected(self) -> None:
        selected = list(self.table.selection())
        if not selected:
            return
        words = self.words_by_key
        preview = "、".join(str(words[key]["word"]) for key in selected[:5])
        if len(selected) > 5:
            preview += "……"
        # 确认框打开期间不弹新题；关闭后在 finally 中恢复倒计时。
        if self.timer is not None:
            self.root.after_cancel(self.timer)
            self.timer = None
        try:
            confirmed = messagebox.askyesno(
                "删除所选词",
                f"删除选中的 {len(selected)} 个词及其答题记录？\n\n{preview}",
                default="no",
                parent=self.root,
            )
            if not confirmed:
                return
            try:
                db.delete_words(selected, db_path=self.db_path)
            except (sqlite3.Error, ValueError) as exc:
                messagebox.showerror(
                    "删除失败", str(exc), parent=self.card or self.root
                )
                return
            self.refresh()
            if not self.words_by_key:
                self.pause()
        finally:
            if self.running and self.card is None and self.timer is None:
                self.timer = self.root.after(0, self.tick)

    def import_file(self) -> None:
        path = filedialog.askopenfilename(
            parent=self.root, filetypes=[("本地词库", "*.txt *.csv")]
        )
        if not path:
            return
        try:
            batch = db.import_legacy_text_file(
                Path(path), db_path=self.db_path
            )
        except (OSError, ValueError, sqlite3.Error) as exc:
            messagebox.showerror("导入失败", str(exc), parent=self.root)
            return
        self.refresh()
        self.status.set(f"已导入或更新 {len(batch)} 个词条")

    def change_corner(self, event: tk.Event | None = None) -> None:
        del event
        old_corner = str(self._known_settings.get("corner", DEFAULT_CORNER))
        try:
            db.update_settings(
                {"corner": self.position.get()}, db_path=self.db_path
            )
        except (sqlite3.Error, ValueError) as exc:
            self.position.set(old_corner)
            messagebox.showerror("保存失败", str(exc), parent=self.root)
            return
        self._reload_settings(report_errors=True)

    def change_startup(self) -> None:
        try:
            win_utils.set_startup(self.startup.get())
        except OSError as exc:
            self.startup.set(not self.startup.get())
            messagebox.showerror("自启动设置失败", str(exc), parent=self.root)

    def open_web_workbench(self) -> None:
        server = self.web_server
        ready = False
        try:
            ready = server.is_ready()
            if not ready:
                server.start()
                ready = server.wait_until_ready(timeout=WEB_MANUAL_WAIT_SECONDS)
        except Exception as exc:
            self.web_status = f"本地 Web 工作台不可用：{exc}"
        else:
            self.web_status = server.message
        if not ready:
            messagebox.showerror(
                "Web 工作台不可用",
                self.web_status or "本地 Web 工作台未能启动，请检查 fastapi 与 uvicorn 依赖。",
                parent=self.root,
            )
            return
        webbrowser.open(server.url)

    def create_desktop_shortcut(self) -> None:
        try:
            shortcut_path = win_utils.create_desktop_shortcut()
        except (OSError, ValueError) as exc:
            self.status.set("创建桌面快捷方式失败")
            messagebox.showerror("创建桌面快捷方式失败", str(exc), parent=self.root)
            return
        self.status.set(f"已创建桌面快捷方式：{shortcut_path.name}")
        messagebox.showinfo(
            "桌面快捷方式已创建",
            f"已在当前用户桌面创建“{shortcut_path.name}”。",
            parent=self.root,
        )

    def toggle(self) -> None:
        if self.running:
            self.pause()
            return
        if not self.refresh(report_errors=True):
            return
        if not self.words_by_key:
            return
        try:
            amount = int(self.amount.get())
            if not 1 <= amount <= 86400:
                raise ValueError
        except ValueError:
            messagebox.showerror(
                "间隔无效", "请输入 1 到 86400 的整数。", parent=self.root
            )
            return
        try:
            db.update_settings(
                {"interval": amount, "unit": self.unit.get()},
                db_path=self.db_path,
            )
        except (sqlite3.Error, ValueError) as exc:
            messagebox.showerror("保存失败", str(exc), parent=self.root)
            return
        if self._reload_settings(report_errors=True) is None:
            return

        self.running = True
        self.switch.configure(text="暂停")
        for widget in (self.entry, self.unit, self.import_btn):
            widget.configure(state="disabled")
        self.schedule()

    def pause(self) -> None:
        self.running = False
        if self.timer is not None:
            self.root.after_cancel(self.timer)
            self.timer = None
        if self.card is not None:
            self.card.destroy()
            self.card = None
        self.key = None
        self.revealed = False
        self.switch.configure(
            text="开始运行",
            state="normal" if self.words_by_key else "disabled",
        )
        self.entry.configure(state="normal")
        self.unit.configure(state="readonly")
        self.import_btn.configure(state="normal")
        self.status.set("已暂停")

    def schedule(self) -> None:
        settings = self._reload_settings(report_errors=True)
        if settings is None:
            self.pause()
            self.status.set("读取设置失败，已暂停")
            return
        self.deadline = max(
            time.monotonic() + self.seconds, self.quiet_until
        )
        self.tick()

    def tick(self) -> None:
        self.timer = None
        now = time.monotonic()
        left = math.ceil(self.deadline - now)
        if left <= 0:
            self.show_card()
            return
        prefix = "免打扰中" if now < self.quiet_until else "运行中"
        self.status.set(
            f"{prefix} · 距下次提醒 {left // 60:02d}:{left % 60:02d}"
        )
        self.timer = self.root.after(1000, self.tick)

    # ------------------------------------------------------------------
    # 单词 / 语境卡片
    # ------------------------------------------------------------------

    def _make_label(
        self,
        parent: tk.Misc,
        text: str,
        size: int,
        color: str,
        wrap: int,
        **kwargs: Any,
    ) -> tk.Label:
        return tk.Label(
            parent,
            text=text,
            wraplength=wrap,
            bg=CARD_BG,
            fg=color,
            font=(FONT_FAMILY, size),
            justify="center",
            **kwargs,
        )

    @staticmethod
    def _fit_sentence_text_height(sentence_text: tk.Text) -> int:
        sentence_text.update_idletasks()
        counted = sentence_text.count("1.0", "end-1c", "displaylines")
        if isinstance(counted, tuple):
            lines = int(counted[0]) if counted else 0
        else:
            lines = int(counted or 0)
        height = max(1, lines)
        sentence_text.configure(height=height)
        return height

    def _build_context_sentence(
        self, card: tk.Toplevel, sentence: str
    ) -> tk.Text:
        widget = tk.Text(
            card,
            wrap="word",
            width=SENTENCE_TEXT_WIDTH_CHARS,
            height=1,
            bg=CARD_BG,
            fg=WORD_COLOR,
            font=(FONT_FAMILY, 16),
            relief="flat",
            borderwidth=0,
            highlightthickness=0,
            padx=0,
            pady=0,
            cursor="arrow",
            takefocus=0,
        )
        widget.tag_configure(
            TARGET_TAG,
            font=(FONT_FAMILY, 16, "bold"),
            underline=True,
            foreground=ACCENT_COLOR,
        )
        widget.configure(state="normal")
        for text, highlighted in parse_highlighted_sentence(sentence):
            if not text:
                continue
            if highlighted:
                widget.insert("end", text, (TARGET_TAG,))
            else:
                widget.insert("end", text)
        widget.configure(state="disabled")
        widget.grid(row=0, column=0, sticky="ew")
        # 只读文本不应抢走 1/2 快捷键焦点；若被程序聚焦，也直接转交卡片按键逻辑。
        widget.bind("<Button-1>", lambda _event: "break")
        widget.bind("<KeyPress>", self._forward_card_key)
        widget.bind("<KeyRelease>", lambda event: self.held.discard(event.keycode))
        return widget

    def _forward_card_key(self, event: tk.Event) -> str:
        self.press(event)
        return "break"

    def show_card(self) -> None:
        settings = self._reload_settings(report_errors=True)
        if settings is None:
            self.pause()
            self.status.set("读取设置失败，已暂停")
            return
        try:
            row = db.choose_word(db_path=self.db_path)
        except (sqlite3.Error, ValueError) as exc:
            self.pause()
            self.status.set("读取词条失败，已暂停")
            messagebox.showerror("抽取词条失败", str(exc), parent=self.root)
            return
        if row is None:
            self.pause()
            self.status.set("词库为空，请先导入或添加词条")
            return

        self.key = str(row["word_key"])
        decision = decide_card_mode(row)
        self.mode = decision.mode
        self.retry_sentence = decision.retry_sentence
        self.status.set("等待本次核对")

        card = self.card = tk.Toplevel(self.root)
        card.withdraw()
        card.title("语境自测" if self.mode == CARD_MODE_CONTEXT else "单词自测")
        card.attributes("-topmost", True)
        card.configure(bg=CARD_BG, padx=28, pady=22)
        card.columnconfigure(0, weight=1)
        self.revealed = False
        self.held = set()
        self.meaning = None
        self.detail_frame = None
        self.sentence_text = None
        wrap = max(240, min(480, card.winfo_screenwidth() - 80))

        if self.mode == CARD_MODE_CONTEXT:
            sentence = str(row["example_sentence"]).strip()
            self.sentence_text = self._build_context_sentence(card, sentence)

            self.detail_frame = tk.Frame(card, bg=CARD_BG)
            self.detail_frame.columnconfigure(0, weight=1)
            word_label = tk.Label(
                self.detail_frame,
                text=str(row["word"]),
                wraplength=wrap,
                bg=CARD_BG,
                fg=WORD_COLOR,
                font=(FONT_FAMILY, 20, "bold"),
                justify="center",
            )
            word_label.pack(anchor="center", pady=(0, 2))
            self.meaning = self._make_label(
                self.detail_frame,
                str(row["meaning"]),
                14,
                MEANING_COLOR,
                wrap,
            )
            self.meaning.pack(anchor="center", pady=(0, 4))
            translation = str(
                row.get("sentence_translation") or ""
            ).strip() or "（暂无例句翻译）"
            translation_label = self._make_label(
                self.detail_frame,
                translation,
                11,
                SOFT_COLOR,
                wrap,
            )
            translation_label.pack(anchor="center")
            self.hint = self._make_label(
                card,
                "看语境回忆画线词义 · 认识按 1  /  不认识按 2",
                11,
                SOFT_COLOR,
                wrap,
            )
            self.hint.grid(row=2, column=0, pady=(10, 0))
        else:
            self._make_label(
                card, str(row["word"]), 28, WORD_COLOR, wrap
            ).grid(row=0, column=0, pady=(0, 8))
            self.meaning = self._make_label(
                card, str(row["meaning"]), 16, MEANING_COLOR, wrap
            )
            self.hint = self._make_label(
                card, "认识按 1  /  不认识按 2", 11, SOFT_COLOR, wrap
            )
            self.hint.grid(row=2, column=0, pady=(10, 0))

        card.protocol("WM_DELETE_WINDOW", self.pause)
        card.bind("<KeyPress>", self.press)
        card.bind(
            "<KeyRelease>", lambda event: self.held.discard(event.keycode)
        )
        self.place_card()
        transparent = False
        if self.mode == CARD_MODE_CONTEXT:
            # Tk 的 Text 只有在实际映射并经过一次事件循环后才完成按宽度换行；
            # 先透明映射，精确计算 displaylines，再恢复不透明，避免高度裁剪或大块留白。
            try:
                card.attributes("-alpha", 0.0)
                transparent = True
            except tk.TclError:
                pass
        card.deiconify()
        if self.mode == CARD_MODE_CONTEXT and self.sentence_text is not None:
            card.update()
            self._fit_sentence_text_height(self.sentence_text)
            self.place_card()
            if transparent:
                card.attributes("-alpha", 1.0)
        card.lift()
        card.focus_force()
        self.ready = time.monotonic() + HOLD_REPEAT_GUARD_SECONDS

        if decision.retry_sentence:
            self.scheduler.schedule(self.key)

    def place_card(self) -> None:
        card = self.card
        if card is None:
            return
        card.update_idletasks()
        width, height = card.winfo_screenwidth(), card.winfo_screenheight()
        left = top = right = bottom = 24
        if sys.platform == "win32":
            area = wintypes.RECT()
            # SPI_GETWORKAREA 返回主显示器扣除任务栏后的可用区域。
            if ctypes.windll.user32.SystemParametersInfoW(
                0x0030, 0, ctypes.byref(area), 0
            ):
                left += area.left
                top += area.top
                right += width - area.right
                bottom += height - area.bottom
        corner = str(self._known_settings.get("corner", DEFAULT_CORNER))
        horizontal = f"+{left}" if "左" in corner else f"-{right}"
        vertical = f"+{top}" if "上" in corner else f"-{bottom}"
        card.geometry(horizontal + vertical)

    def press(self, event: tk.Event) -> None:
        choice = _choice_from_keysym(str(event.keysym))
        if choice is None or event.keycode in self.held:
            return
        self.held.add(event.keycode)
        if time.monotonic() < self.ready:
            return
        if not self.revealed:
            self._reveal_card()
            return
        self._finish_review(is_correct=choice == 1)

    def _reveal_card(self) -> None:
        self.revealed = True
        if self.mode == CARD_MODE_CONTEXT and self.detail_frame is not None:
            self.detail_frame.grid(
                row=1, column=0, sticky="ew", pady=(14, 0)
            )
        elif self.meaning is not None:
            self.meaning.grid(row=1, column=0)
        self.hint.configure(text="记对了按 1  /  记错了按 2")
        self.place_card()

    def _finish_review(self, is_correct: bool) -> None:
        key = self.key
        if key is None:
            return
        try:
            _, should_generate_sentence = db.record_review(
                key, is_correct, db_path=self.db_path
            )
        except KeyError:
            # 该词已被 Web 端并发删除：关闭当前卡片并继续正常运行。
            if self.card is not None:
                self.card.destroy()
            self.card = None
            self.key = None
            self.revealed = False
            self.refresh()
            if self.running:
                self.schedule()
            return
        except (sqlite3.Error, ValueError) as exc:
            messagebox.showerror(
                "保存失败", str(exc), parent=self.card or self.root
            )
            self.held.clear()
            return

        card = self.card
        self.card = None
        self.key = None
        if card is not None:
            card.destroy()
        self.refresh()
        if should_generate_sentence:
            self.scheduler.schedule(key)
        if self.running:
            self.schedule()


def _open_browser_when_ready(
    web_server: EmbeddedWebServer, timeout: float = WEB_READY_WAIT_SECONDS
) -> bool:
    """在后台等待内嵌/复用服务就绪后打开工作台；用于手动启动的一次性引导。"""

    try:
        if web_server.wait_until_ready(timeout=timeout):
            webbrowser.open(web_server.url)
            return True
    except Exception:
        pass
    return False


def main() -> None:
    arguments = sys.argv[1:]
    login = "--login" in arguments
    no_browser = "--no-browser" in arguments
    mutex_handle: int | None = None
    if sys.platform == "win32":
        try:
            mutex_handle = win_utils.acquire_single_instance_mutex()
        except OSError as exc:
            root = tk.Tk()
            root.withdraw()
            messagebox.showerror("启动失败", str(exc), parent=root)
            try:
                root.destroy()
            except tk.TclError:
                pass
            return
        if mutex_handle is None:
            # 已有实例时不再创建 Tk 窗口：手动启动直接唤起工作台，登录启动静默退出。
            if not login and not no_browser:
                webbrowser.open(WEB_URL)
            return

    root = tk.Tk()
    root.withdraw()
    try:
        db.init_db()
        application = App(root, login=login)
        if not login:
            root.deiconify()
            if not no_browser:
                threading.Thread(
                    target=_open_browser_when_ready,
                    args=(application.web_server,),
                    name="vocabulary-browser-opener",
                    daemon=True,
                ).start()
        root.mainloop()
    except (OSError, ValueError, sqlite3.Error) as exc:
        messagebox.showerror(
            "启动失败",
            f"{exc}\n请检查 {db.DEFAULT_DB_PATH} 和目录写入权限。",
            parent=root,
        )
        try:
            root.destroy()
        except tk.TclError:
            pass
    finally:
        if sys.platform == "win32":
            win_utils.release_single_instance_mutex(mutex_handle)


if __name__ == "__main__":
    main()

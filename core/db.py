"""SQLite 存储层：词库、学习进度、设置与 Prompt 模板。

本模块只依赖 Python 标准库与同包的纯标准库提示词模块，桌面弹窗端可直接导入。
所有公开的数据库操作都接受可选的 ``db_path``，便于测试和未来切换存储位置；
省略时使用项目根目录的 ``data/vocab.db``。
"""

from __future__ import annotations

import csv
import json
import random
import sqlite3
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .prompts import BUILTIN_PROMPT_TEMPLATES

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "vocab.db"
DEFAULT_LEGACY_PROGRESS_PATH = PROJECT_ROOT / "progress.json"

IMPORTANCE_WEIGHTS: dict[int, float] = {
    1: 0.4,
    2: 0.6,
    3: 1.0,
    4: 1.5,
    5: 2.2,
}

DEFAULT_SETTINGS: dict[str, str] = {
    "interval": "5",
    "unit": "分钟",
    "corner": "右下角",
    "stubborn_threshold": "3",
}
VALID_UNITS = frozenset({"分钟", "秒"})
VALID_CORNERS = frozenset({"左上角", "右上角", "左下角", "右下角"})
VALID_SENTENCE_STATUSES = frozenset({"none", "pending", "ready", "failed"})

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS words (
    word_key TEXT PRIMARY KEY,
    word TEXT NOT NULL,
    meaning TEXT NOT NULL,
    importance INTEGER NOT NULL DEFAULT 3 CHECK (importance BETWEEN 1 AND 5),
    ai_reason TEXT NOT NULL DEFAULT '',
    correct INTEGER NOT NULL DEFAULT 0 CHECK (correct >= 0),
    wrong INTEGER NOT NULL DEFAULT 0 CHECK (wrong >= 0),
    is_stubborn INTEGER NOT NULL DEFAULT 0 CHECK (is_stubborn IN (0, 1)),
    example_sentence TEXT NOT NULL DEFAULT '',
    sentence_translation TEXT NOT NULL DEFAULT '',
    sentence_status TEXT NOT NULL DEFAULT 'none'
        CHECK (sentence_status IN ('none', 'pending', 'ready', 'failed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS prompt_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    stage TEXT NOT NULL,
    content TEXT NOT NULL,
    default_content TEXT NOT NULL DEFAULT '',
    is_builtin INTEGER NOT NULL DEFAULT 0 CHECK (is_builtin IN (0, 1)),
    is_active INTEGER NOT NULL DEFAULT 0 CHECK (is_active IN (0, 1)),
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_prompt_templates_one_active
    ON prompt_templates (is_active) WHERE is_active = 1;

CREATE TABLE IF NOT EXISTS app_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_TEXT_DELIMITERS = ("\t", ",", "，")
_HEADER_WORD_NAMES = frozenset({"word", "单词", "词汇", "英文单词"})
_HEADER_MEANING_NAMES = frozenset({"meaning", "释义", "中文释义", "中文", "意思"})


def _utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _resolve_db_path(db_path: str | Path | None) -> Path:
    return DEFAULT_DB_PATH if db_path is None else Path(db_path)


@contextmanager
def db_connection(
    db_path: str | Path | None = None,
) -> Iterator[sqlite3.Connection]:
    """打开数据库连接并保证提交/回滚/关闭。

    每次连接都会先设置 WAL、5 秒忙等待和启用外键约束。
    """

    path = _resolve_db_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        yield conn
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()


def _begin_immediate(conn: sqlite3.Connection) -> None:
    """在尚未开启事务时获取写锁，避免读改写状态出现竞态。"""

    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


def _require_text(value: Any, field: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} 必须是字符串")
    text = value.strip()
    if not allow_empty and not text:
        raise ValueError(f"{field} 不能为空")
    return text


def normalize_word_key(word: str) -> str:
    """按规范生成主键：``word.strip().casefold()``。"""

    return _require_text(word, "word").casefold()


def _coerce_integer(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{field} 必须是整数")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip(), 10)
        except ValueError as exc:
            raise ValueError(f"{field} 必须是整数") from exc
    raise ValueError(f"{field} 必须是整数")


def _coerce_importance(value: Any) -> int:
    number = _coerce_integer(value, "importance")
    if not 1 <= number <= 5:
        raise ValueError("importance 必须是 1~5 的整数")
    return number


def _coerce_nonnegative_int(value: Any, field: str) -> int:
    number = _coerce_integer(value, field)
    if number < 0:
        raise ValueError(f"{field} 必须是非负整数")
    return number


def _coerce_flag(value: Any, field: str) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int) and value in (0, 1):
        return value
    raise ValueError(f"{field} 必须是布尔值或 0/1")


def _fetch_word(conn: sqlite3.Connection, word_key: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM words WHERE word_key = ?", (word_key,)
    ).fetchone()
    return dict(row) if row is not None else None


def _validate_settings_patch(patch: Mapping[str, Any]) -> dict[str, str]:
    if not isinstance(patch, Mapping):
        raise ValueError("设置更新内容必须是字典")

    unknown = sorted(set(patch) - set(DEFAULT_SETTINGS))
    if unknown:
        raise ValueError(f"未知设置项：{', '.join(unknown)}")

    normalised: dict[str, str] = {}
    for key, value in patch.items():
        if key == "interval":
            number = _coerce_integer(value, key)
            if not 1 <= number <= 86400:
                raise ValueError("interval 必须是 1~86400 的整数")
            normalised[key] = str(number)
        elif key == "stubborn_threshold":
            number = _coerce_integer(value, key)
            if number <= 0:
                raise ValueError("stubborn_threshold 必须是正整数")
            normalised[key] = str(number)
        elif key == "unit":
            unit = _require_text(value, key)
            if unit not in VALID_UNITS:
                raise ValueError("unit 只能是“分钟”或“秒”")
            normalised[key] = unit
        elif key == "corner":
            corner = _require_text(value, key)
            if corner not in VALID_CORNERS:
                raise ValueError("corner 必须是四个屏幕角落之一")
            normalised[key] = corner
    return normalised


def _typed_settings(storage: Mapping[str, str]) -> dict[str, Any]:
    return {
        "interval": int(storage["interval"]),
        "unit": storage["unit"],
        "corner": storage["corner"],
        "stubborn_threshold": int(storage["stubborn_threshold"]),
    }


def _read_settings(conn: sqlite3.Connection) -> dict[str, Any]:
    rows = conn.execute("SELECT key, value FROM app_settings").fetchall()
    stored = {
        row["key"]: row["value"]
        for row in rows
        if row["key"] in DEFAULT_SETTINGS
    }
    merged = {
        key: str(stored.get(key, DEFAULT_SETTINGS[key]))
        for key in DEFAULT_SETTINGS
    }
    return _typed_settings(_validate_settings_patch(merged))


def _apply_settings_patch(
    conn: sqlite3.Connection, patch: Mapping[str, Any]
) -> dict[str, Any]:
    normalised = _validate_settings_patch(patch)
    if normalised:
        conn.executemany(
            """
            INSERT INTO app_settings (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            list(normalised.items()),
        )
    return _read_settings(conn)


def get_settings(db_path: str | Path | None = None) -> dict[str, Any]:
    """返回共享设置，数值型设置（interval、stubborn_threshold）为 int。"""

    with db_connection(db_path) as conn:
        return _read_settings(conn)


def update_settings(
    patch: Mapping[str, Any], db_path: str | Path | None = None
) -> dict[str, Any]:
    """校验并部分更新设置；任何字段不合法时整批不写入。"""

    normalised = _validate_settings_patch(patch)
    with db_connection(db_path) as conn:
        _begin_immediate(conn)
        _apply_settings_patch(conn, normalised)
        return _read_settings(conn)


def _seed_settings(conn: sqlite3.Connection) -> None:
    conn.executemany(
        "INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, ?)",
        list(DEFAULT_SETTINGS.items()),
    )


def _seed_builtin_templates(conn: sqlite3.Connection) -> None:
    now = _utc_now()
    for template in BUILTIN_PROMPT_TEMPLATES:
        # 已存在的同名模板不覆盖：用户修改内容和恢复默认值都必须保留。
        conn.execute(
            """
            INSERT OR IGNORE INTO prompt_templates
                (name, stage, content, default_content, is_builtin, is_active, updated_at)
            VALUES (?, ?, ?, ?, 1, 0, ?)
            """,
            (
                template["name"],
                template["stage"],
                template["content"],
                template["content"],
                now,
            ),
        )

    active = conn.execute(
        "SELECT 1 FROM prompt_templates WHERE is_active = 1 LIMIT 1"
    ).fetchone()
    if active is not None:
        return

    fallback = conn.execute(
        "SELECT id FROM prompt_templates WHERE is_builtin = 1 ORDER BY id LIMIT 1"
    ).fetchone()
    if fallback is not None:
        conn.execute(
            "UPDATE prompt_templates SET is_active = 1, updated_at = ? WHERE id = ?",
            (now, fallback["id"]),
        )


def _migrate_legacy_progress(conn: sqlite3.Connection, legacy_path: Path) -> None:
    try:
        text = legacy_path.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"progress.json 必须是 UTF-8 编码：{legacy_path}") from exc
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"progress.json 不是合法 JSON（{legacy_path}）：{exc.msg}"
        ) from exc
    if not isinstance(raw, Mapping):
        raise ValueError("progress.json 的顶层必须是 JSON 对象")

    legacy_words = raw.get("words", {})
    if not isinstance(legacy_words, Mapping):
        raise ValueError("progress.json 的 words 必须是对象")

    now = _utc_now()
    aggregated: dict[str, dict[str, Any]] = {}
    for legacy_key, entry in legacy_words.items():
        if not isinstance(entry, Mapping):
            raise ValueError(f"progress.json 词条 {legacy_key!r} 必须是对象")

        raw_word = entry.get("word", legacy_key)
        word = _require_text(raw_word, "progress.json 中的 word")
        word_key = normalize_word_key(word)
        meaning = _require_text(
            entry.get("meaning"), f"progress.json 中 {word!r} 的 meaning"
        )
        correct = _coerce_nonnegative_int(
            entry.get("correct", 0), f"progress.json 中 {word!r} 的 correct"
        )
        wrong = _coerce_nonnegative_int(
            entry.get("wrong", 0), f"progress.json 中 {word!r} 的 wrong"
        )

        if word_key in aggregated:
            # 极少数旧数据可能在大小写归一后冲突：合并统计和释义，绝不静默丢词。
            item = aggregated[word_key]
            item["correct"] += correct
            item["wrong"] += wrong
            if meaning not in item["meanings"]:
                item["meanings"].append(meaning)
            continue

        aggregated[word_key] = {
            "word": word,
            "meanings": [meaning],
            "correct": correct,
            "wrong": wrong,
        }

    for word_key, item in aggregated.items():
        conn.execute(
            """
            INSERT INTO words (
                word_key, word, meaning, importance, ai_reason,
                correct, wrong, is_stubborn, example_sentence,
                sentence_translation, sentence_status, created_at, updated_at
            ) VALUES (?, ?, ?, 3, '', ?, ?, 0, '', '', 'none', ?, ?)
            """,
            (
                word_key,
                item["word"],
                "；".join(item["meanings"]),
                item["correct"],
                item["wrong"],
                now,
                now,
            ),
        )

    settings_patch = {
        key: raw[key]
        for key in ("interval", "unit", "corner")
        if key in raw
    }
    if settings_patch:
        _apply_settings_patch(conn, settings_patch)


def init_db(
    db_path: str | Path | None = None,
    legacy_progress_path: str | Path | None = None,
) -> None:
    """初始化三张表、默认数据，并在满足条件时只读迁移旧版 progress.json。

    仅当 ``words`` 表为空且旧文件存在时才迁移。旧文件仅作为读取源，绝不改写。
    默认旧文件为项目根目录的 ``progress.json``；传入自定义 ``db_path`` 时，
    如不希望读取项目真实旧数据，应同时显式传入 ``legacy_progress_path``。
    """

    legacy_path = (
        DEFAULT_LEGACY_PROGRESS_PATH
        if legacy_progress_path is None
        else Path(legacy_progress_path)
    )

    with db_connection(db_path) as conn:
        conn.executescript(_SCHEMA_SQL)
        _begin_immediate(conn)
        _seed_settings(conn)
        _seed_builtin_templates(conn)

        words_empty = (
            conn.execute("SELECT 1 FROM words LIMIT 1").fetchone() is None
        )
        if words_empty and legacy_path.is_file():
            _migrate_legacy_progress(conn, legacy_path)


def upsert_words(
    items: Iterable[Mapping[str, Any]],
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """批量入库或更新词条。

    新词默认重要度 3；重复 ``word_key`` 只更新释义、重要度和 AI 理由，
    由调用方省略重要度或理由时保留原值。展示原形、答题统计、顽固词状态、
    例句及创建时间均不会被覆盖。同时接受提取结果的 ``reason`` 别名。
    """

    if isinstance(items, (str, bytes, Mapping)):
        raise ValueError("items 必须是词条字典的可迭代对象")
    try:
        item_list = list(items)
    except TypeError as exc:
        raise ValueError("items 必须是词条字典的可迭代对象") from exc
    if not item_list:
        return []

    saved_keys: list[str] = []
    with db_connection(db_path) as conn:
        _begin_immediate(conn)
        now = _utc_now()
        for index, item in enumerate(item_list):
            if not isinstance(item, Mapping):
                raise ValueError(f"items[{index}] 必须是字典")

            raw_word = item.get("word")
            if raw_word is None:
                raw_word = item.get("word_key")
            word = _require_text(raw_word, f"items[{index}].word")
            word_key = normalize_word_key(word)

            supplied_key = item.get("word_key")
            if supplied_key is not None and normalize_word_key(supplied_key) != word_key:
                raise ValueError(
                    f"items[{index}].word_key 与 word.strip().casefold() 不一致"
                )

            meaning = _require_text(item.get("meaning"), f"items[{index}].meaning")
            existing = _fetch_word(conn, word_key)

            if "importance" in item:
                importance = _coerce_importance(item["importance"])
            elif existing is not None:
                importance = existing["importance"]
            else:
                importance = 3

            has_reason = "ai_reason" in item or "reason" in item
            if has_reason:
                raw_reason = (
                    item["ai_reason"] if "ai_reason" in item else item["reason"]
                )
                ai_reason = _require_text(
                    raw_reason, f"items[{index}].ai_reason", allow_empty=True
                )
            elif existing is not None:
                ai_reason = existing["ai_reason"]
            else:
                ai_reason = ""

            conn.execute(
                """
                INSERT INTO words (
                    word_key, word, meaning, importance, ai_reason,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(word_key) DO UPDATE SET
                    meaning = excluded.meaning,
                    importance = excluded.importance,
                    ai_reason = excluded.ai_reason,
                    updated_at = excluded.updated_at
                """,
                (
                    word_key,
                    word,
                    meaning,
                    importance,
                    ai_reason,
                    now,
                    now,
                ),
            )
            saved_keys.append(word_key)

        result: list[dict[str, Any]] = []
        for key in saved_keys:
            record = _fetch_word(conn, key)
            if record is None:  # pragma: no cover - 防御性断言
                raise RuntimeError(f"词条写入后未能读取：{key}")
            result.append(record)
        return result


def _decode_text_file(path: Path) -> str:
    raw = path.read_bytes()
    last_error: UnicodeDecodeError | None = None
    for encoding in ("utf-8-sig", "gbk", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError as exc:
            last_error = exc
    raise ValueError(f"无法用 UTF-8-SIG/GBK 解码文件：{path}") from last_error


def _detect_text_delimiter(line: str) -> str | None:
    in_quotes = False
    index = 0
    while index < len(line):
        character = line[index]
        if character == '"':
            if in_quotes and index + 1 < len(line) and line[index + 1] == '"':
                index += 2
                continue
            in_quotes = not in_quotes
        elif not in_quotes and character in _TEXT_DELIMITERS:
            return character
        index += 1
    return None


def _parse_legacy_text(text: str) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    first_record_checked = False

    for line_number, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue

        delimiter = _detect_text_delimiter(line)
        if delimiter is None:
            raise ValueError(f"第 {line_number} 行未找到可识别的分隔符")
        try:
            row = next(csv.reader([line], delimiter=delimiter))
        except csv.Error as exc:
            raise ValueError(f"第 {line_number} 行 CSV 格式无效") from exc

        fields = [field.strip() for field in row]
        if not first_record_checked:
            first_record_checked = True
            if (
                len(fields) >= 2
                and fields[0].casefold() in _HEADER_WORD_NAMES
                and fields[1].casefold() in _HEADER_MEANING_NAMES
            ):
                continue

        if len(fields) < 2 or not fields[0]:
            raise ValueError(f"第 {line_number} 行缺少单词或释义")
        # 两列格式最常用；未加引号的释义把分隔符当作普通字符时也一并保留。
        meaning = (
            fields[1].strip()
            if len(fields) == 2
            else delimiter.join(fields[1:]).strip()
        )
        if not meaning:
            raise ValueError(f"第 {line_number} 行缺少释义")
        items.append({"word": fields[0], "meaning": meaning})

    return items


def import_legacy_text_file(
    path: str | Path,
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """导入两列的旧版 TXT/CSV（单词 + 释义）。

    自动兼容 UTF-8-SIG 与 GBK，支持英文逗号、中文逗号和 Tab 分隔，允许
    可选的 ``word,meaning`` 表头。重复词通过 ``upsert_words`` 合并并保留历史。
    任何格式错误都会在写库前抛出 ``ValueError``。
    """

    source = Path(path)
    text = _decode_text_file(source)
    items = _parse_legacy_text(text)
    if not items:
        return []
    return upsert_words(items, db_path=db_path)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def list_words(
    search: str | None = None,
    importance: int | str | None = None,
    only_wrong: bool = False,
    only_stubborn: bool = False,
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """按英文/释义/理由搜索并筛选词条。

    ``only_wrong`` 表示累计答错次数大于 0；可与重要度和顽固词条件组合。
    """

    clauses: list[str] = []
    params: list[Any] = []

    if search is not None:
        if not isinstance(search, str):
            raise ValueError("search 必须是字符串")
        term = search.strip()
        if term:
            word_pattern = f"%{_escape_like(term.casefold())}%"
            text_pattern = f"%{_escape_like(term)}%"
            clauses.append(
                "(word_key LIKE ? ESCAPE '\\' "
                "OR meaning LIKE ? ESCAPE '\\' "
                "OR ai_reason LIKE ? ESCAPE '\\')"
            )
            params.extend([word_pattern, text_pattern, text_pattern])

    if importance is not None:
        clauses.append("importance = ?")
        params.append(_coerce_importance(importance))
    if only_wrong:
        clauses.append("wrong > 0")
    if only_stubborn:
        clauses.append("is_stubborn = 1")

    sql = "SELECT * FROM words"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY word_key COLLATE NOCASE ASC"

    with db_connection(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(row) for row in rows]


def get_word(
    word_key: str, db_path: str | Path | None = None
) -> dict[str, Any] | None:
    key = normalize_word_key(word_key)
    with db_connection(db_path) as conn:
        return _fetch_word(conn, key)


def update_word(
    word_key: str,
    meaning: str | None = None,
    importance: int | str | None = None,
    ai_reason: str | None = None,
    word: str | None = None,
    *,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """编辑词条基础信息；不影响统计、顽固词、例句或主键。

    展示原形只允许改为归一化后主键相同的拼写（例如调整大小写）。
    """

    key = normalize_word_key(word_key)
    updates: dict[str, Any] = {}
    if meaning is not None:
        updates["meaning"] = _require_text(meaning, "meaning")
    if importance is not None:
        updates["importance"] = _coerce_importance(importance)
    if ai_reason is not None:
        updates["ai_reason"] = _require_text(ai_reason, "ai_reason", allow_empty=True)
    if word is not None:
        display_word = _require_text(word, "word")
        if normalize_word_key(display_word) != key:
            raise ValueError("不能通过 update_word 改变 word_key")
        updates["word"] = display_word
    if not updates:
        raise ValueError("至少提供一个要更新的字段")

    with db_connection(db_path) as conn:
        _begin_immediate(conn)
        if _fetch_word(conn, key) is None:
            raise KeyError(key)
        assignments = ", ".join(f"{column} = ?" for column in updates)
        conn.execute(
            f"UPDATE words SET {assignments}, updated_at = ? WHERE word_key = ?",
            [*updates.values(), _utc_now(), key],
        )
        updated = _fetch_word(conn, key)
        if updated is None:  # pragma: no cover - 防御性断言
            raise RuntimeError(f"词条更新后未能读取：{key}")
        return updated


def delete_words(
    word_keys: Iterable[str] | str,
    db_path: str | Path | None = None,
) -> int:
    """按规范化主键批量删除词条，返回实际删除数量。"""

    if isinstance(word_keys, str):
        raw_keys: Iterable[Any] = [word_keys]
    else:
        try:
            raw_keys = list(word_keys)
        except TypeError as exc:
            raise ValueError("word_keys 必须是主键的可迭代对象") from exc

    keys = [
        normalize_word_key(raw_key)
        for raw_key in raw_keys
    ]
    unique_keys = list(dict.fromkeys(keys))
    if not unique_keys:
        return 0

    deleted = 0
    with db_connection(db_path) as conn:
        _begin_immediate(conn)
        for start in range(0, len(unique_keys), 500):
            chunk = unique_keys[start : start + 500]
            placeholders = ", ".join("?" for _ in chunk)
            cursor = conn.execute(
                f"DELETE FROM words WHERE word_key IN ({placeholders})", chunk
            )
            deleted += max(cursor.rowcount, 0)
    return deleted


def calculate_word_weight(
    importance: int | str, correct: int | str, wrong: int | str
) -> float:
    """按规范 4.1 的公式计算抽词权重。"""

    score = _coerce_importance(importance)
    correct_count = _coerce_nonnegative_int(correct, "correct")
    wrong_count = _coerce_nonnegative_int(wrong, "wrong")
    coefficient = IMPORTANCE_WEIGHTS[score]
    return coefficient * (
        1.0 + 2.0 * (wrong_count + 1) / (correct_count + 1)
    )


def choose_word(db_path: str | Path | None = None) -> dict[str, Any] | None:
    """按重要度系数与正确/错误统计加权随机抽取一个词；空词库返回 None。"""

    with db_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM words ORDER BY word_key COLLATE NOCASE ASC"
        ).fetchall()
    if not rows:
        return None

    weights = [
        calculate_word_weight(row["importance"], row["correct"], row["wrong"])
        for row in rows
    ]
    total = sum(weights)
    needle = random.random() * total
    cumulative = 0.0
    for row, weight in zip(rows, weights):
        cumulative += weight
        if needle < cumulative:
            return dict(row)
    return dict(rows[-1])


def record_review(
    word_key: str,
    is_correct: bool,
    db_path: str | Path | None = None,
) -> tuple[dict[str, Any], bool]:
    """结算一次答题，返回 ``(更新后的词条, 是否应触发生成例句)``。

    仅当本次答错、当前未锁定且净错 ``wrong - correct`` 达到阈值时锁定为
    顽固词并把例句状态设为 ``pending``。答对永远不自动解除锁定。
    """

    correct_flag = bool(_coerce_flag(is_correct, "is_correct"))
    key = normalize_word_key(word_key)

    with db_connection(db_path) as conn:
        _begin_immediate(conn)
        current = _fetch_word(conn, key)
        if current is None:
            raise KeyError(key)

        now = _utc_now()
        should_generate_sentence = False
        if correct_flag:
            conn.execute(
                "UPDATE words SET correct = correct + 1, updated_at = ? "
                "WHERE word_key = ?",
                (now, key),
            )
        else:
            new_wrong = current["wrong"] + 1
            threshold = _read_settings(conn)["stubborn_threshold"]
            should_trigger = (
                current["is_stubborn"] == 0
                and (new_wrong - current["correct"]) >= threshold
            )
            if should_trigger:
                conn.execute(
                    "UPDATE words SET wrong = ?, is_stubborn = 1, "
                    "sentence_status = 'pending', updated_at = ? "
                    "WHERE word_key = ?",
                    (new_wrong, now, key),
                )
                should_generate_sentence = True
            else:
                conn.execute(
                    "UPDATE words SET wrong = ?, updated_at = ? WHERE word_key = ?",
                    (new_wrong, now, key),
                )

        updated = _fetch_word(conn, key)
        if updated is None:  # pragma: no cover - 防御性断言
            raise RuntimeError(f"词条结算后未能读取：{key}")
        return updated, should_generate_sentence


def update_sentence(
    word_key: str,
    sentence: str,
    translation: str,
    status: str,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """写入/更新助记例句、中文翻译和例句状态。"""

    key = normalize_word_key(word_key)
    sentence_text = _require_text(sentence, "sentence", allow_empty=True)
    translation_text = _require_text(translation, "translation", allow_empty=True)
    if not isinstance(status, str):
        raise ValueError("status 必须是字符串")
    status_value = status.strip()
    if status_value not in VALID_SENTENCE_STATUSES:
        raise ValueError("status 只能是 none / pending / ready / failed")

    with db_connection(db_path) as conn:
        _begin_immediate(conn)
        if _fetch_word(conn, key) is None:
            raise KeyError(key)
        conn.execute(
            """
            UPDATE words
            SET example_sentence = ?, sentence_translation = ?,
                sentence_status = ?, updated_at = ?
            WHERE word_key = ?
            """,
            (sentence_text, translation_text, status_value, _utc_now(), key),
        )
        updated = _fetch_word(conn, key)
        if updated is None:  # pragma: no cover - 防御性断言
            raise RuntimeError(f"例句更新后未能读取：{key}")
        return updated


def set_stubborn(
    word_key: str,
    is_stubborn: bool,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """手动开关顽固词标记；这是解除锁定状态的唯一业务接口。"""

    key = normalize_word_key(word_key)
    flag = _coerce_flag(is_stubborn, "is_stubborn")
    with db_connection(db_path) as conn:
        _begin_immediate(conn)
        if _fetch_word(conn, key) is None:
            raise KeyError(key)
        conn.execute(
            "UPDATE words SET is_stubborn = ?, updated_at = ? WHERE word_key = ?",
            (flag, _utc_now(), key),
        )
        updated = _fetch_word(conn, key)
        if updated is None:  # pragma: no cover - 防御性断言
            raise RuntimeError(f"顽固词状态更新后未能读取：{key}")
        return updated


def _fetch_template(
    conn: sqlite3.Connection, template_id: int
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM prompt_templates WHERE id = ?", (template_id,)
    ).fetchone()
    return dict(row) if row is not None else None


def _coerce_template_id(template_id: Any) -> int:
    try:
        value = _coerce_integer(template_id, "template_id")
    except ValueError as exc:
        raise ValueError("template_id 必须是正整数") from exc
    if value <= 0:
        raise ValueError("template_id 必须是正整数")
    return value


def list_prompt_templates(
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    with db_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM prompt_templates ORDER BY id ASC"
        ).fetchall()
    return [dict(row) for row in rows]


def get_prompt_template(
    template_id: int, db_path: str | Path | None = None
) -> dict[str, Any] | None:
    clean_id = _coerce_template_id(template_id)
    with db_connection(db_path) as conn:
        return _fetch_template(conn, clean_id)


def get_active_prompt_template(
    db_path: str | Path | None = None,
) -> dict[str, Any] | None:
    with db_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM prompt_templates WHERE is_active = 1 LIMIT 1"
        ).fetchone()
    return dict(row) if row is not None else None


def create_prompt_template(
    name: str,
    stage: str,
    content: str,
    *,
    make_active: bool = False,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """新建自定义模板；默认不会抢占当前激活模板。"""

    clean_name = _require_text(name, "name")
    clean_stage = _require_text(stage, "stage")
    clean_content = _require_text(content, "content")
    if not isinstance(make_active, bool):
        raise ValueError("make_active 必须是布尔值")

    now = _utc_now()
    with db_connection(db_path) as conn:
        _begin_immediate(conn)
        if make_active:
            conn.execute(
                "UPDATE prompt_templates SET is_active = 0 WHERE is_active = 1"
            )
        try:
            cursor = conn.execute(
                """
                INSERT INTO prompt_templates
                    (name, stage, content, default_content, is_builtin, is_active, updated_at)
                VALUES (?, ?, ?, '', 0, ?, ?)
                """,
                (clean_name, clean_stage, clean_content, int(make_active), now),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"模板名称已存在：{clean_name}") from exc
        created = _fetch_template(conn, int(cursor.lastrowid))
        if created is None:  # pragma: no cover - 防御性断言
            raise RuntimeError("模板创建后未能读取")
        return created


def update_prompt_template(
    template_id: int,
    *,
    name: str | None = None,
    stage: str | None = None,
    content: str | None = None,
    db_path: str | Path | None = None,
) -> dict[str, Any]:
    """编辑模板内容；内置模板的名称与阶段固定，正文允许自定义。"""

    clean_id = _coerce_template_id(template_id)
    if name is None and stage is None and content is None:
        raise ValueError("至少提供一个要更新的字段")

    clean_name = _require_text(name, "name") if name is not None else None
    clean_stage = _require_text(stage, "stage") if stage is not None else None
    clean_content = _require_text(content, "content") if content is not None else None

    with db_connection(db_path) as conn:
        _begin_immediate(conn)
        existing = _fetch_template(conn, clean_id)
        if existing is None:
            raise KeyError(clean_id)
        if existing["is_builtin"]:
            if clean_name is not None and clean_name != existing["name"]:
                raise ValueError("内置模板名称不可修改")
            if clean_stage is not None and clean_stage != existing["stage"]:
                raise ValueError("内置模板阶段不可修改")

        updates: dict[str, Any] = {}
        if clean_name is not None and clean_name != existing["name"]:
            updates["name"] = clean_name
        if clean_stage is not None and clean_stage != existing["stage"]:
            updates["stage"] = clean_stage
        if clean_content is not None and clean_content != existing["content"]:
            updates["content"] = clean_content
        if not updates:
            return existing

        assignments = ", ".join(f"{column} = ?" for column in updates)
        try:
            conn.execute(
                f"UPDATE prompt_templates SET {assignments}, updated_at = ? WHERE id = ?",
                [*updates.values(), _utc_now(), clean_id],
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError(f"模板名称已存在：{clean_name}") from exc
        updated = _fetch_template(conn, clean_id)
        if updated is None:  # pragma: no cover - 防御性断言
            raise RuntimeError("模板更新后未能读取")
        return updated


def delete_prompt_template(
    template_id: int, db_path: str | Path | None = None
) -> bool:
    """删除自定义模板；若删除的是激活模板，会自动激活一个剩余模板。"""

    clean_id = _coerce_template_id(template_id)
    with db_connection(db_path) as conn:
        _begin_immediate(conn)
        existing = _fetch_template(conn, clean_id)
        if existing is None:
            return False
        if existing["is_builtin"]:
            raise ValueError("内置模板不可删除")

        was_active = existing["is_active"] == 1
        conn.execute("DELETE FROM prompt_templates WHERE id = ?", (clean_id,))
        if was_active:
            fallback = conn.execute(
                "SELECT id FROM prompt_templates "
                "ORDER BY is_builtin DESC, id ASC LIMIT 1"
            ).fetchone()
            if fallback is not None:
                conn.execute(
                    "UPDATE prompt_templates SET is_active = 1, updated_at = ? "
                    "WHERE id = ?",
                    (_utc_now(), fallback["id"]),
                )
        return True


def set_active_prompt_template(
    template_id: int, db_path: str | Path | None = None
) -> dict[str, Any]:
    clean_id = _coerce_template_id(template_id)
    with db_connection(db_path) as conn:
        _begin_immediate(conn)
        existing = _fetch_template(conn, clean_id)
        if existing is None:
            raise KeyError(clean_id)
        if existing["is_active"] == 1:
            return existing

        conn.execute(
            "UPDATE prompt_templates SET is_active = 0 WHERE is_active = 1"
        )
        conn.execute(
            "UPDATE prompt_templates SET is_active = 1, updated_at = ? WHERE id = ?",
            (_utc_now(), clean_id),
        )
        activated = _fetch_template(conn, clean_id)
        if activated is None:  # pragma: no cover - 防御性断言
            raise RuntimeError("模板激活后未能读取")
        return activated


def restore_builtin_template(
    template_id: int, db_path: str | Path | None = None
) -> dict[str, Any]:
    """把单个内置模板正文恢复为入库时保存的原始文本。"""

    clean_id = _coerce_template_id(template_id)
    with db_connection(db_path) as conn:
        _begin_immediate(conn)
        existing = _fetch_template(conn, clean_id)
        if existing is None:
            raise KeyError(clean_id)
        if not existing["is_builtin"]:
            raise ValueError("仅内置模板可恢复默认内容")
        if existing["content"] == existing["default_content"]:
            return existing
        conn.execute(
            "UPDATE prompt_templates SET content = default_content, updated_at = ? "
            "WHERE id = ?",
            (_utc_now(), clean_id),
        )
        restored = _fetch_template(conn, clean_id)
        if restored is None:  # pragma: no cover - 防御性断言
            raise RuntimeError("模板恢复后未能读取")
        return restored


def restore_builtin_templates(
    db_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """一键把全部内置模板恢复为各自原始正文，返回恢复后的内置模板。"""

    with db_connection(db_path) as conn:
        _begin_immediate(conn)
        conn.execute(
            "UPDATE prompt_templates SET content = default_content, updated_at = ? "
            "WHERE is_builtin = 1",
            (_utc_now(),),
        )
        rows = conn.execute(
            "SELECT * FROM prompt_templates WHERE is_builtin = 1 ORDER BY id ASC"
        ).fetchall()
        return [dict(row) for row in rows]


__all__ = [
    "DEFAULT_DB_PATH",
    "DEFAULT_LEGACY_PROGRESS_PATH",
    "DEFAULT_SETTINGS",
    "IMPORTANCE_WEIGHTS",
    "PROJECT_ROOT",
    "VALID_CORNERS",
    "VALID_SENTENCE_STATUSES",
    "VALID_UNITS",
    "calculate_word_weight",
    "choose_word",
    "create_prompt_template",
    "db_connection",
    "delete_prompt_template",
    "delete_words",
    "get_active_prompt_template",
    "get_prompt_template",
    "get_settings",
    "get_word",
    "import_legacy_text_file",
    "init_db",
    "list_prompt_templates",
    "list_words",
    "normalize_word_key",
    "record_review",
    "restore_builtin_template",
    "restore_builtin_templates",
    "set_active_prompt_template",
    "set_stubborn",
    "update_prompt_template",
    "update_sentence",
    "update_settings",
    "update_word",
    "upsert_words",
]

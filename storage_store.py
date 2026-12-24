"""本地持久化存储（SQLite）：用户反馈记录 + 每日额度计数。

阶段 6.1：把原来的 feedback/feedback.jsonl 和 feedback/usage.json 迁到 SQLite。
读取/写入的入口有两个：
- `storage_mcp.py`：stdio MCP Server，把这里的读写包成 5 个工具（主路径）；
- `storage.py`：门面，常驻 MCP 会话调用上面那个 Server，失败时直接降级用本模块。

为什么换 SQLite：
- 额度 +1 用一条原子 UPSERT（`ON CONFLICT ... count = count + 1 RETURNING`），
  两个浏览器会话同时扣额度不会互相覆盖（JSON 的“读出来 +1 再写回”会丢计数）；
- 反馈只追加、可按 verdict 查询，不再整文件扫描解析；
- 仍然是单文件（默认 `feedback/lunch.db`，已在 .gitignore 的 feedback/ 目录下），
  部署时把 `AGENT_STORAGE_DB` 指到持久化磁盘即可；云端要跨重启保留可把
  `AGENT_STORAGE_MCP_URL` 指向远程存储 MCP（见 storage.py）。

只依赖标准库，离线可测。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

DEFAULT_DB_NAME = "lunch.db"
SCHEMA_VERSION = "1"
MAX_SEARCHES = 20
MAX_TEXT = 500
MAX_ANSWER = 20000


def default_db_path(environ=None) -> Path:
    """数据库路径：优先 AGENT_STORAGE_DB，否则项目 feedback/lunch.db。"""
    env = os.environ if environ is None else environ
    override = str(env.get("AGENT_STORAGE_DB", "") or "").strip()
    if override:
        return Path(override)
    return Path(__file__).with_name("feedback") / DEFAULT_DB_NAME


def today_str(today: str | None = None) -> str:
    return today or datetime.now().strftime("%Y-%m-%d")


def _legacy_feedback_path(db_path: Path, environ=None) -> Path:
    env = os.environ if environ is None else environ
    override = str(env.get("AGENT_FEEDBACK_PATH", "") or "").strip()
    return Path(override) if override else db_path.parent / "feedback.jsonl"


def _legacy_usage_path(db_path: Path, environ=None) -> Path:
    env = os.environ if environ is None else environ
    override = str(env.get("AGENT_USAGE_PATH", "") or "").strip()
    return Path(override) if override else db_path.parent / "usage.json"


def _clean_record(record: dict) -> dict:
    """只保留白名单字段并做长度/类型清洗；verdict 不合法时抛 ValueError。"""
    if not isinstance(record, dict):
        raise ValueError("反馈记录必须是对象")
    verdict = str(record.get("verdict") or "").strip().lower()
    if verdict not in ("up", "down"):
        raise ValueError("verdict 只能是 up 或 down")
    searches = record.get("searches") or []
    if isinstance(searches, str):
        searches = [searches]
    if not isinstance(searches, (list, tuple)):
        searches = []
    clean_searches = [str(item).strip()[:200] for item in searches if str(item).strip()]
    return {
        "time": str(record.get("time") or datetime.now().astimezone().isoformat(timespec="seconds"))[:64],
        "verdict": verdict,
        "note": str(record.get("note") or "").strip()[:MAX_TEXT],
        "city": str(record.get("city") or "").strip()[:100],
        "area": str(record.get("area") or "").strip()[:100],
        "prompt": str(record.get("prompt") or "").strip()[:2000],
        "answer": str(record.get("answer") or "")[:MAX_ANSWER],
        "searches": clean_searches[:MAX_SEARCHES],
    }


class StorageStore:
    """SQLite 存储。线程安全：每个线程各自持有一条连接（WAL + busy_timeout）。"""

    def __init__(
        self,
        db_path: str | os.PathLike | None = None,
        *,
        environ=None,
        migrate: bool = True,
        timeout: float = 10.0,
    ) -> None:
        self.path = Path(db_path) if db_path else default_db_path(environ)
        self.timeout = float(timeout)
        self._local = threading.local()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()
        if migrate:
            self.import_legacy(environ=environ)

    # ---------- 连接与建表 ----------

    def _connect(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(
                str(self.path), timeout=self.timeout, isolation_level=None
            )
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA busy_timeout = 8000")
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA synchronous = NORMAL")
            except sqlite3.Error:
                # 另一个进程正在切 WAL 时可能短暂 locked，busy_timeout 会兜底后续语句
                pass
            self._local.conn = conn
        return conn

    def close(self) -> None:
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            try:
                conn.close()
            except sqlite3.Error:
                pass
            self._local.conn = None

    def _init_schema(self) -> None:
        conn = self._connect()
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                time TEXT NOT NULL,
                verdict TEXT NOT NULL CHECK (verdict IN ('up', 'down')),
                note TEXT NOT NULL DEFAULT '',
                city TEXT NOT NULL DEFAULT '',
                area TEXT NOT NULL DEFAULT '',
                prompt TEXT NOT NULL DEFAULT '',
                answer TEXT NOT NULL DEFAULT '',
                searches TEXT NOT NULL DEFAULT '[]',
                legacy_key TEXT UNIQUE
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS usage (
                day TEXT PRIMARY KEY,
                count INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)",
            (SCHEMA_VERSION,),
        )

    # ---------- 反馈 ----------

    def add_feedback(self, record: dict) -> int:
        """追加一条反馈，返回新 id。字段不合法抛 ValueError，数据库错误抛 sqlite3.Error。"""
        clean = _clean_record(record)
        cur = self._connect().execute(
            "INSERT INTO feedback(time, verdict, note, city, area, prompt, answer, searches) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                clean["time"],
                clean["verdict"],
                clean["note"],
                clean["city"],
                clean["area"],
                clean["prompt"],
                clean["answer"],
                json.dumps(clean["searches"], ensure_ascii=False),
            ),
        )
        return int(cur.lastrowid)

    def list_feedback(self, limit: int = 20, verdict: str | None = None) -> list[dict]:
        """按时间倒序（最新在前）返回反馈；verdict 可筛 up/down。"""
        try:
            safe_limit = max(1, min(int(limit), 200))
        except (TypeError, ValueError):
            safe_limit = 20
        sql = (
            "SELECT id, time, verdict, note, city, area, prompt, answer, searches "
            "FROM feedback"
        )
        params: list[Any] = []
        verdict = str(verdict or "").strip().lower()
        if verdict in ("up", "down"):
            sql += " WHERE verdict = ?"
            params.append(verdict)
        sql += " ORDER BY id DESC LIMIT ?"
        params.append(safe_limit)
        rows = self._connect().execute(sql, params).fetchall()
        items: list[dict] = []
        for row in rows:
            item = dict(row)
            try:
                parsed = json.loads(item.get("searches") or "[]")
                item["searches"] = parsed if isinstance(parsed, list) else []
            except ValueError:
                item["searches"] = []
            items.append(item)
        return items

    def feedback_count(self, verdict: str | None = None) -> int:
        verdict = str(verdict or "").strip().lower()
        if verdict in ("up", "down"):
            row = self._connect().execute(
                "SELECT COUNT(*) AS n FROM feedback WHERE verdict = ?", (verdict,)
            ).fetchone()
        else:
            row = self._connect().execute(
                "SELECT COUNT(*) AS n FROM feedback"
            ).fetchone()
        return int(row["n"]) if row else 0

    # ---------- 每日额度 ----------

    def read_daily_usage(self, day: str | None = None) -> int:
        row = self._connect().execute(
            "SELECT count FROM usage WHERE day = ?", (today_str(day),)
        ).fetchone()
        if not row:
            return 0
        try:
            return max(0, int(row["count"]))
        except (TypeError, ValueError):
            return 0

    def increment_daily_usage(self, day: str | None = None) -> tuple[bool, int]:
        """当天计数 +1（原子）；成功返回 (True, 新值)，失败返回 (False, 尽力读到的值)。"""
        target_day = today_str(day)
        try:
            row = self._connect().execute(
                "INSERT INTO usage(day, count) VALUES (?, 1) "
                "ON CONFLICT(day) DO UPDATE SET count = usage.count + 1 "
                "RETURNING count",
                (target_day,),
            ).fetchone()
            return True, int(row["count"])
        except sqlite3.Error:
            try:
                return False, self.read_daily_usage(target_day)
            except sqlite3.Error:
                return False, 0

    # ---------- 旧 JSON / JSONL 迁移 ----------

    def import_legacy(self, environ=None) -> dict:
        """把旧的 feedback.jsonl / usage.json 导入 SQLite；可重复调用，只导新增。"""
        feedback_file = _legacy_feedback_path(self.path, environ)
        usage_file = _legacy_usage_path(self.path, environ)
        summary = {"feedback_imported": 0, "usage_imported": False}
        conn = self._connect()

        if feedback_file.is_file():
            try:
                lines = feedback_file.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                lines = []
            for raw in lines:
                raw = raw.strip()
                if not raw:
                    continue
                key = hashlib.sha1(raw.encode("utf-8")).hexdigest()
                try:
                    record = json.loads(raw)
                    clean = _clean_record(record)
                except (ValueError, TypeError):
                    continue
                try:
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO feedback"
                        "(time, verdict, note, city, area, prompt, answer, searches, legacy_key) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            clean["time"],
                            clean["verdict"],
                            clean["note"],
                            clean["city"],
                            clean["area"],
                            clean["prompt"],
                            clean["answer"],
                            json.dumps(clean["searches"], ensure_ascii=False),
                            key,
                        ),
                    )
                    if cur.rowcount:
                        summary["feedback_imported"] += 1
                except sqlite3.Error:
                    continue

        meta_key = "legacy_usage_imported:" + str(usage_file)
        try:
            done = conn.execute(
                "SELECT value FROM meta WHERE key = ?", (meta_key,)
            ).fetchone()
            if done is None and usage_file.is_file():
                imported = False
                try:
                    data = json.loads(usage_file.read_text(encoding="utf-8"))
                    day = str(data.get("date") or "").strip()
                    count = max(0, int(data.get("count", 0)))
                    if len(day) == 10 and count > 0:
                        conn.execute(
                            "INSERT INTO usage(day, count) VALUES (?, ?) "
                            "ON CONFLICT(day) DO UPDATE SET count = MAX(usage.count, excluded.count)",
                            (day, count),
                        )
                        imported = True
                except (OSError, ValueError, TypeError, AttributeError):
                    imported = False
                conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                    (meta_key, "1" if imported else "0"),
                )
                summary["usage_imported"] = imported
        except sqlite3.Error:
            pass

        return summary

    def info(self) -> dict:
        return {
            "db_path": str(self.path),
            "feedback_total": self.feedback_count(),
            "feedback_down": self.feedback_count("down"),
            "today_usage": self.read_daily_usage(),
            "schema_version": SCHEMA_VERSION,
        }

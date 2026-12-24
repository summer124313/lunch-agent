"""存储门面：app.py 只 import 这里，不直接碰 SQLite 或 MCP 细节。

为什么要有这一层：
- 主路径走存储 MCP（`storage_mcp.py`，stdio）：常驻一个后台线程跑事件循环、
  保持一条 MCP 会话反复调用，避免每次 Streamlit rerun 都重启 Python 子进程（约 2 秒）；
- MCP 启动失败/调用失败时自动降级为直接读写同一个 SQLite 文件（数据不丢、页面不崩），
  并用日志说明降级原因；同一进程不会反复重试坏掉的 MCP；
- 配置走环境变量（或云端 Secrets，经 access.SECRET_KEYS 桥接）：
    AGENT_STORAGE_DB        SQLite 路径，默认 feedback/lunch.db
    AGENT_STORAGE_MCP       设为 off/0/false 时强制直连 SQLite（不启 MCP 子进程）
    AGENT_STORAGE_MCP_URL   远程存储 MCP 的 URL（设了就代替本地 stdio；云端持久化用）
    AGENT_STORAGE_MCP_SCRIPT 自定义本地 server 脚本路径（排障/测试用）

对外函数（都不会抛异常，失败返回空值/False，和旧的文件读写行为一致）：
    add_feedback(record) -> bool
    list_feedback(limit=20, verdict="") -> list[dict]
    read_daily_usage(today=None) -> int
    increment_daily_usage(today=None) -> tuple[bool, int]
    backend() -> "mcp" / "direct" / "fallback"
    storage.info() -> dict（用于排障）
    shutdown() / reset()（测试与退出时关闭常驻会话）
"""

from __future__ import annotations

import asyncio
import atexit
import json
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Any

import storage_store

logger = logging.getLogger("lunch_agent.storage")

MCP_TIMEOUT_SECONDS = 15.0
MCP_SERVER_SCRIPT = Path(__file__).with_name("storage_mcp.py")
DIRECT_MODES = frozenset({"0", "off", "false", "no", "direct"})


class StorageMCPError(RuntimeError):
    """存储 MCP 启动或调用失败（门面会捕获并降级，不向上抛）。"""


def _describe(exc: BaseException) -> str:
    """把 anyio/ExceptionGroup 展开成能读的一句话。"""
    nested = getattr(exc, "exceptions", None)
    if nested:
        return "; ".join(_describe(item) for item in nested[:3])
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


class StorageMCPClient:
    """常驻 MCP 会话：后台线程持有事件循环 + `Client` 上下文，主线程跨线程提交调用。"""

    def __init__(
        self,
        db_path: str | os.PathLike,
        *,
        url: str = "",
        script: str | os.PathLike | None = None,
        timeout: float = MCP_TIMEOUT_SECONDS,
    ) -> None:
        self.db_path = Path(db_path)
        self.url = str(url or "").strip()
        self.script = Path(script) if script else MCP_SERVER_SCRIPT
        self.timeout = float(timeout)
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._client: Any = None
        self._stop: asyncio.Event | None = None
        self._error: BaseException | None = None
        self._broken = False
        self._closed = False

    # ---------- 生命周期 ----------

    def _start(self) -> None:
        with self._lock:
            if self._closed:
                raise StorageMCPError("存储 MCP 会话已关闭")
            if self._broken:
                raise StorageMCPError(self._error_text() or "存储 MCP 不可用")
            if (
                self._thread is not None
                and self._ready.is_set()
                and self._error is None
                and self._thread.is_alive()
            ):
                return
            self._error = None
            self._ready.clear()
            self._thread = threading.Thread(
                target=self._run, name="storage-mcp", daemon=True
            )
            self._thread.start()
            self._ready.wait(self.timeout + 5.0)
            if self._error is not None or self._loop is None:
                self._broken = True
                raise StorageMCPError(f"存储 MCP 启动失败：{self._error_text()}")

    def _error_text(self) -> str:
        return _describe(self._error) if self._error is not None else ""

    def _run(self) -> None:
        try:
            asyncio.run(self._main())
        except BaseException as exc:  # noqa: BLE001 - 后台线程不能把异常漏给解释器
            self._error = self._error or exc
        finally:
            self._loop = None
            self._client = None
            self._ready.set()

    async def _main(self) -> None:
        from mcp import Client
        from mcp.client.stdio import StdioServerParameters

        try:
            if self.url:
                target: Any = self.url
            else:
                env = dict(os.environ)
                env["AGENT_STORAGE_DB"] = str(self.db_path)
                env.setdefault("PYTHONUTF8", "1")
                target = StdioServerParameters(
                    command=sys.executable,
                    args=["-X", "utf8", str(self.script), "--db", str(self.db_path)],
                    env=env,
                    cwd=str(self.script.parent),
                )
            async with Client(target, read_timeout_seconds=self.timeout) as client:
                await client.list_tools()
                self._loop = asyncio.get_running_loop()
                self._client = client
                self._stop = asyncio.Event()
                self._ready.set()
                await self._stop.wait()
        except BaseException as exc:  # noqa: BLE001
            self._error = self._error or exc

    def call(self, tool: str, arguments: dict) -> str:
        self._start()
        with self._lock:
            loop, client = self._loop, self._client
        if loop is None or client is None or loop.is_closed():
            self._broken = True
            raise StorageMCPError("存储 MCP 会话不可用")

        async def invoke():
            return await client.call_tool(tool, arguments)

        future = asyncio.run_coroutine_threadsafe(invoke(), loop)
        try:
            result = future.result(timeout=self.timeout)
        except BaseException as exc:  # noqa: BLE001
            self._broken = True
            try:
                future.cancel()
            except Exception:  # noqa: BLE001
                pass
            raise StorageMCPError(f"存储 MCP 调用失败：{_describe(exc)}") from exc

        text = "".join(
            str(getattr(block, "text", "") or "")
            for block in (getattr(result, "content", None) or [])
        )
        if getattr(result, "is_error", False):
            raise StorageMCPError(text.strip() or "存储 MCP 工具报错")
        return text

    def close(self) -> None:
        self._closed = True
        loop, stop, thread = self._loop, self._stop, self._thread
        if loop is not None and stop is not None:
            try:
                loop.call_soon_threadsafe(stop.set)
            except RuntimeError:
                pass
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=3.0)
        self._thread = None
        self._loop = None
        self._client = None
        self._stop = None


# ---------- 模块级单例状态 ----------


def _config(environ=None) -> tuple[Path, bool, str, Path]:
    env = os.environ if environ is None else environ
    db_path = storage_store.default_db_path(env)
    mode = str(env.get("AGENT_STORAGE_MCP", "") or "").strip().lower()
    url = str(env.get("AGENT_STORAGE_MCP_URL", "") or "").strip()
    script_text = str(env.get("AGENT_STORAGE_MCP_SCRIPT", "") or "").strip()
    script = Path(script_text) if script_text else MCP_SERVER_SCRIPT
    return db_path, mode in DIRECT_MODES, url, script


_state_lock = threading.RLock()
_state: dict[str, Any] = {
    "key": None,
    "client": None,
    "store": None,
    "degraded": "",
    "backend": "",
}


def _reset_locked() -> None:
    client = _state.get("client")
    store = _state.get("store")
    _state.update(key=None, client=None, store=None, degraded="", backend="")
    if client is not None:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass
    if store is not None:
        try:
            store.close()
        except Exception:  # noqa: BLE001
            pass


def _ensure(environ=None) -> tuple[StorageMCPClient | None, storage_store.StorageStore, str]:
    """返回 (MCP 客户端或 None, 直连 Store, 已降级原因)。"""
    db_path, direct, url, script = _config(environ)
    key = (str(db_path), direct, url, str(script))
    with _state_lock:
        if _state["key"] != key:
            _reset_locked()
            _state["key"] = key
            _state["backend"] = "direct" if direct else "mcp"
        if _state["store"] is None:
            _state["store"] = storage_store.StorageStore(db_path)
        store = _state["store"]
        if direct or _state["degraded"]:
            return None, store, str(_state["degraded"] or "已按配置关闭 MCP")
        if _state["client"] is None:
            _state["client"] = StorageMCPClient(db_path, url=url, script=script)
        return _state["client"], store, ""


def _degrade(client: StorageMCPClient, reason: str) -> None:
    with _state_lock:
        if _state.get("client") is client:
            _state["client"] = None
        _state["degraded"] = reason
        _state["backend"] = "fallback"
    try:
        client.close()
    except Exception:  # noqa: BLE001
        pass


def _mcp_json(tool: str, arguments: dict, environ=None) -> dict | None:
    """走 MCP 调一个工具并解析 JSON；不可用/失败时标记降级并返回 None。"""
    client, store, _degraded = _ensure(environ)
    if client is None:
        return None
    try:
        text = client.call(tool, arguments)
        payload = json.loads(text) if text else None
    except Exception as exc:  # noqa: BLE001 - 任何异常都降级，不让页面报错
        reason = _describe(exc)
        logger.warning("存储 MCP 调用 %s 失败，改为直接读写 SQLite：%s", tool, reason)
        _degrade(client, reason)
        return None
    if not isinstance(payload, dict):
        logger.warning("存储 MCP 工具 %s 返回不是 JSON 对象，改为直接读写 SQLite", tool)
        _degrade(client, "返回不是 JSON 对象")
        return None
    return payload


# ---------- 对外 API ----------


def add_feedback(record: dict) -> bool:
    """保存一条反馈；成功 True，记录不合法或写入失败 False（不抛异常）。"""
    try:
        clean = storage_store._clean_record(record)
    except ValueError as exc:
        logger.warning("反馈记录不合法：%s", exc)
        return False

    payload = _mcp_json("add_feedback", {**clean, "searches": clean["searches"]})
    if isinstance(payload, dict) and payload.get("ok"):
        return True
    if isinstance(payload, dict):
        logger.warning("存储 MCP 写入反馈失败：%s", payload.get("error"))

    _client, store, _degraded = _ensure()
    try:
        store.add_feedback(clean)
        return True
    except Exception:  # noqa: BLE001
        logger.exception("保存反馈失败")
        return False


def list_feedback(limit: int = 20, verdict: str = "") -> list[dict]:
    """最近反馈（最新在前）；失败返回空列表。"""
    payload = _mcp_json("list_feedback", {"limit": int(limit), "verdict": verdict or ""})
    if isinstance(payload, dict) and payload.get("ok") and isinstance(payload.get("items"), list):
        return payload["items"]
    _client, store, _degraded = _ensure()
    try:
        return store.list_feedback(limit=limit, verdict=verdict or None)
    except Exception:  # noqa: BLE001
        logger.exception("读取反馈失败")
        return []


def read_daily_usage(today: str | None = None) -> int:
    """某天（默认今天）已用次数；失败按 0 算。"""
    day = storage_store.today_str(today)
    payload = _mcp_json("get_daily_usage", {"day": day})
    if isinstance(payload, dict) and payload.get("ok"):
        try:
            return max(0, int(payload.get("count", 0)))
        except (TypeError, ValueError):
            pass
    _client, store, _degraded = _ensure()
    try:
        return store.read_daily_usage(day)
    except Exception:  # noqa: BLE001
        logger.exception("读取每日额度失败")
        return 0


def increment_daily_usage(today: str | None = None) -> tuple[bool, int]:
    """某天（默认今天）已用次数 +1；返回 (是否成功, 计数)。"""
    day = storage_store.today_str(today)
    payload = _mcp_json("increment_daily_usage", {"day": day})
    if isinstance(payload, dict) and payload.get("ok"):
        try:
            return True, max(0, int(payload.get("count", 0)))
        except (TypeError, ValueError):
            pass
    _client, store, _degraded = _ensure()
    try:
        return store.increment_daily_usage(day)
    except Exception:  # noqa: BLE001
        logger.exception("更新每日额度失败")
        return False, 0


def backend() -> str:
    """当前存储后端：mcp（正常）/ direct（配置直连）/ fallback（MCP 失败降级）/ 空（尚未使用）。"""
    with _state_lock:
        return str(_state.get("backend") or "")


def degraded_reason() -> str:
    with _state_lock:
        return str(_state.get("degraded") or "")


def info() -> dict:
    """排障用：当前配置、后端、降级原因、数据库概况。"""
    db_path, direct, url, script = _config()
    _client, store, degraded = _ensure()
    details = store.info()
    details.update(
        {
            "backend": backend(),
            "degraded": degraded,
            "configured_mode": "direct" if direct else ("mcp-url" if url else "mcp-stdio"),
            "server_script": str(script),
        }
    )
    return details


def shutdown() -> None:
    """关闭常驻会话（进程退出或测试清理时调用）。"""
    with _state_lock:
        _reset_locked()


# reset 是 shutdown 的别名，便于测试里 monkeypatch 后重置单例
reset = shutdown

atexit.register(shutdown)

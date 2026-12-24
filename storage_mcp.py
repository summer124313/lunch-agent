"""存储 MCP Server（stdio）：把反馈记录和每日额度计数通过 MCP 协议暴露出去。

和 `mcp_probe.py` / 高德那个远程 Streamable HTTP server 不同，这是**本地 stdio**
传输：由客户端（`storage.py`）拉起一个子进程，通过 stdin/stdout 说 JSON-RPC。
所以阶段 2 记的坑在这里用得上——命令用 `sys.executable` 绝对路径，不依赖 PATH。

手动启动（排障时用，会等 stdin EOF）：
    python storage_mcp.py --db feedback/lunch.db

工具（5 个，全部返回 JSON 字符串，业务失败返回 {"ok": false, "error": ...} 而不是崩）：
    add_feedback(time, verdict, note, city, area, prompt, answer, searches)
    list_feedback(limit, verdict)
    get_daily_usage(day)
    increment_daily_usage(day)
    storage_info()
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# 允许 `python storage_mcp.py` 直接运行时找到同目录的 storage_store
sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp.server.mcpserver import MCPServer  # noqa: E402

import storage_store  # noqa: E402


def _dump(payload: dict) -> str:
    return json.dumps(payload, ensure_ascii=False)


def build_server(db_path: str | Path | None = None) -> MCPServer:
    """构造存储 MCP Server；db_path 为空时用 storage_store.default_db_path()。"""
    store = storage_store.StorageStore(db_path)
    server = MCPServer(
        "lunch-storage",
        instructions=(
            "午餐推荐助手的本地存储服务：记录用户反馈（👍/👎 + 原因）和每日调用额度计数。"
            "数据存在 SQLite；金额、评分等与店铺相关的内容不在这里。"
        ),
        log_level="WARNING",
    )

    @server.tool()
    def add_feedback(
        time: str,
        verdict: str,
        city: str = "",
        area: str = "",
        prompt: str = "",
        answer: str = "",
        note: str = "",
        searches: list[str] | None = None,
    ) -> str:
        """追加一条用户反馈。verdict 只能是 up 或 down（必填），note 为用户留言。返回 {"ok": true, "id": 新记录编号}。"""
        try:
            new_id = store.add_feedback(
                {
                    "time": time,
                    "verdict": verdict,
                    "city": city,
                    "area": area,
                    "prompt": prompt,
                    "answer": answer,
                    "note": note,
                    "searches": searches or [],
                }
            )
            return _dump({"ok": True, "id": new_id})
        except Exception as exc:  # 业务失败交给调用方决定是否降级，不让 Server 崩
            return _dump({"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    @server.tool()
    def list_feedback(limit: int = 20, verdict: str = "") -> str:
        """按时间倒序返回最近的反馈记录（最多 200 条）；verdict 传 up/down 可筛选。返回 {"ok": true, "items": [...]}。"""
        try:
            items = store.list_feedback(limit=limit, verdict=verdict or None)
            return _dump({"ok": True, "items": items, "count": len(items)})
        except Exception as exc:
            return _dump({"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    @server.tool()
    def get_daily_usage(day: str = "") -> str:
        """读取某天（YYYY-MM-DD，留空为今天）的已用调用次数。返回 {"ok": true, "day": ..., "count": N}。"""
        try:
            target = storage_store.today_str(day or None)
            return _dump(
                {"ok": True, "day": target, "count": store.read_daily_usage(target)}
            )
        except Exception as exc:
            return _dump({"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    @server.tool()
    def increment_daily_usage(day: str = "") -> str:
        """某天（留空为今天）的已用调用次数原子 +1。返回 {"ok": true, "day": ..., "count": 新值}。"""
        try:
            target = storage_store.today_str(day or None)
            ok, count = store.increment_daily_usage(target)
            return _dump({"ok": ok, "day": target, "count": count})
        except Exception as exc:
            return _dump({"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    @server.tool()
    def storage_info() -> str:
        """返回存储位置与计数概况：数据库路径、反馈总数、差评数、今日已用次数。"""
        try:
            return _dump({"ok": True, **store.info()})
        except Exception as exc:
            return _dump({"ok": False, "error": f"{type(exc).__name__}: {exc}"})

    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="lunch-agent 本地存储 MCP Server（stdio）")
    parser.add_argument(
        "--db",
        default="",
        help="SQLite 路径；不传则读 AGENT_STORAGE_DB，默认 feedback/lunch.db",
    )
    args = parser.parse_args(argv)
    server = build_server(args.db or None)
    server.run("stdio")


if __name__ == "__main__":
    main()

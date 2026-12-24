"""离线测试：存储 MCP（6.1）——SQLite 存储、旧 JSON 迁移、stdio Server/常驻客户端与降级。"""

import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import access
import agent
import storage
import storage_store
from streamlit.testing.v1 import AppTest

from test_app_ui import APP_PATH, TEST_PASSWORD, _llm_event, _prepare_env


@pytest.fixture(autouse=True)
def _clean_storage_singleton():
    storage.shutdown()
    yield
    storage.shutdown()


def _use_tmp_env(monkeypatch, tmp_path, *, mcp="stdio", **extra):
    monkeypatch.setenv("AGENT_STORAGE_DB", str(tmp_path / "lunch.db"))
    monkeypatch.delenv("AGENT_USAGE_PATH", raising=False)
    monkeypatch.delenv("AGENT_FEEDBACK_PATH", raising=False)
    monkeypatch.delenv("AGENT_STORAGE_MCP_URL", raising=False)
    monkeypatch.delenv("AGENT_STORAGE_MCP_SCRIPT", raising=False)
    if mcp is None:
        monkeypatch.delenv("AGENT_STORAGE_MCP", raising=False)
    else:
        monkeypatch.setenv("AGENT_STORAGE_MCP", mcp)
    for key, value in extra.items():
        monkeypatch.setenv(key, str(value))


# ---------- StorageStore：SQLite 本身 ----------


def test_store_feedback_roundtrip_filter_and_limits(tmp_path):
    store = storage_store.StorageStore(tmp_path / "lunch.db", migrate=False)
    first = store.add_feedback(
        {
            "time": "2026-12-24T12:00:00+08:00",
            "verdict": "UP",
            "note": "  推荐很准  ",
            "city": "成都",
            "area": "春熙路",
            "prompt": "60 每个人",
            "answer": "推荐 A 店。",
            "searches": ["成都 火锅", " ", "春熙路 火锅"],
        }
    )
    second = store.add_feedback({"verdict": "down", "note": "太远了", "city": "成都"})
    assert isinstance(first, int) and second == first + 1
    assert store.feedback_count() == 2
    assert store.feedback_count("down") == 1

    items = store.list_feedback(limit=5)
    assert [item["verdict"] for item in items] == ["down", "up"]  # 最新在前
    down, up = items
    assert down["id"] == second and down["time"]  # 没传 time 自动补当前时间
    assert up["note"] == "推荐很准"
    assert up["searches"] == ["成都 火锅", "春熙路 火锅"]
    assert store.list_feedback(limit=5, verdict="down") == [down]
    assert store.list_feedback(limit=1, verdict="down") == [down]
    assert store.list_feedback(limit=1, verdict="up")[0]["id"] == first
    assert store.list_feedback(limit=999)[0]["id"] == second  # 超上限也不报错
    assert store.list_feedback(limit="bad")  # 非法 limit 退回默认值


def test_store_rejects_invalid_feedback(tmp_path):
    store = storage_store.StorageStore(tmp_path / "lunch.db", migrate=False)
    for bad in ({"verdict": "meh"}, {}, {"verdict": "up", "searches": "单个词"}):
        if bad.get("verdict") == "up":
            store.add_feedback(bad)  # 字符串 searches 当单个词处理，不算非法
            break
        with pytest.raises(ValueError):
            store.add_feedback(bad)
    assert store.feedback_count() == 1
    assert store.list_feedback()[0]["searches"] == ["单个词"]
    with pytest.raises(ValueError):
        store.add_feedback("not-a-dict")  # type: ignore[arg-type]


def test_store_increment_is_atomic_under_concurrency(tmp_path):
    db_path = tmp_path / "lunch.db"
    store = storage_store.StorageStore(db_path, migrate=False)
    threads = 8
    rounds = 25
    results = []
    errors = []

    def worker():
        try:
            for _ in range(rounds):
                results.append(store.increment_daily_usage())
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    workers = [threading.Thread(target=worker) for _ in range(threads)]
    for thread in workers:
        thread.start()
    for thread in workers:
        thread.join(timeout=30)

    assert not errors
    assert len(results) == threads * rounds
    assert all(ok for ok, _ in results)
    assert sorted(count for _, count in results) == list(range(1, threads * rounds + 1))
    assert store.read_daily_usage() == threads * rounds
    # 另一天互不影响
    assert store.read_daily_usage("2000-01-01") == 0
    ok, count = store.increment_daily_usage("2000-01-01")
    assert (ok, count) == (True, 1)
    assert store.read_daily_usage() == threads * rounds


def test_store_migrates_legacy_files_once(tmp_path):
    feedback_file = tmp_path / "feedback.jsonl"
    usage_file = tmp_path / "usage.json"
    good_lines = [
        json.dumps(
            {
                "time": "2026-12-18T14:12:21+08:00",
                "verdict": "up",
                "note": "",
                "city": "成都",
                "area": "火锅",
                "prompt": "60每个人",
                "answer": "推荐 A 店。",
                "searches": ["成都 火锅"],
            },
            ensure_ascii=False,
        ),
        json.dumps({"verdict": "down", "note": "太远了", "city": "成都"}),
    ]
    feedback_file.write_text(
        "\n".join([good_lines[0], "not-json", '{"verdict": "meh"}', good_lines[1]]) + "\n",
        encoding="utf-8",
    )
    today = datetime.now().strftime("%Y-%m-%d")
    usage_file.write_text(json.dumps({"date": today, "count": 3}), encoding="utf-8")

    store = storage_store.StorageStore(tmp_path / "lunch.db")
    assert store.feedback_count() == 2
    assert store.feedback_count("down") == 1
    assert store.read_daily_usage() == 3
    newest = store.list_feedback(limit=1)[0]
    assert newest["note"] == "太远了" and newest["searches"] == []

    # 再开一次：不重复导入；旧文件里后来追加的一条会补进来
    with feedback_file.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"verdict": "up", "note": "新追加"}) + "\n")
    usage_file.write_text(json.dumps({"date": today, "count": 10}), encoding="utf-8")
    again = storage_store.StorageStore(tmp_path / "lunch.db")
    assert again.feedback_count() == 3
    assert again.list_feedback(limit=1)[0]["note"] == "新追加"
    assert again.read_daily_usage() == 3  # usage 只导一次，不会被旧文件覆盖


def test_store_ignores_corrupt_or_stale_legacy_files(tmp_path):
    (tmp_path / "feedback.jsonl").write_text("broken\n\n{]\n", encoding="utf-8")
    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    (tmp_path / "usage.json").write_text(
        json.dumps({"date": yesterday, "count": 999}), encoding="utf-8"
    )
    store = storage_store.StorageStore(tmp_path / "lunch.db")
    assert store.feedback_count() == 0
    # 昨天的计数只记在昨天名下，不能算进今天
    assert store.read_daily_usage() == 0
    assert store.read_daily_usage(yesterday) == 999

    # usage.json 坏掉时照常启动
    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    (bad_dir / "usage.json").write_text("not-json", encoding="utf-8")
    ok_store = storage_store.StorageStore(bad_dir / "lunch.db")
    assert ok_store.read_daily_usage() == 0


def test_default_db_path_and_env_override(tmp_path):
    assert storage_store.default_db_path({}) == (
        Path(storage_store.__file__).with_name("feedback") / "lunch.db"
    )
    assert storage_store.default_db_path({"AGENT_STORAGE_DB": str(tmp_path / "x.db")}) == (
        tmp_path / "x.db"
    )


def test_store_info_reports_counts(tmp_path):
    store = storage_store.StorageStore(tmp_path / "lunch.db", migrate=False)
    store.add_feedback({"verdict": "down"})
    store.increment_daily_usage()
    info = store.info()
    assert info["db_path"] == str(tmp_path / "lunch.db")
    assert info["feedback_total"] == 1 and info["feedback_down"] == 1
    assert info["today_usage"] == 1 and info["schema_version"] == "1"


def test_secrets_sync_bridges_storage_config():
    env = {}
    applied = access.sync_secrets_to_env(
        {
            "AGENT_STORAGE_DB": "/data/lunch.db",
            "AGENT_STORAGE_MCP": "stdio",
            "AGENT_STORAGE_MCP_URL": "https://storage.example/mcp",
        },
        env,
    )
    assert env["AGENT_STORAGE_DB"] == "/data/lunch.db"
    assert env["AGENT_STORAGE_MCP"] == "stdio"
    assert env["AGENT_STORAGE_MCP_URL"] == "https://storage.example/mcp"
    assert set(applied) == {
        "AGENT_STORAGE_DB",
        "AGENT_STORAGE_MCP",
        "AGENT_STORAGE_MCP_URL",
    }


# ---------- 门面：MCP 主路径、直连模式、降级 ----------


def test_mcp_stdio_roundtrip_and_session_reuse(monkeypatch, tmp_path):
    _use_tmp_env(monkeypatch, tmp_path, mcp=None)  # 默认即 stdio MCP
    assert storage.read_daily_usage() == 0
    assert storage.backend() == "mcp"

    assert storage.increment_daily_usage() == (True, 1)
    started = time.perf_counter()
    assert storage.increment_daily_usage() == (True, 2)
    assert storage.read_daily_usage() == 2
    elapsed = time.perf_counter() - started
    assert elapsed < 1.0  # 常驻会话复用，不再重新起子进程

    ok = storage.add_feedback(
        {
            "verdict": "down",
            "note": "太远了",
            "city": "成都",
            "area": "火锅",
            "prompt": "60每个人",
            "answer": "推荐 A 店。",
            "searches": ["成都 火锅"],
        }
    )
    assert ok is True
    items = storage.list_feedback(limit=5, verdict="down")
    assert len(items) == 1
    assert items[0]["note"] == "太远了" and items[0]["searches"] == ["成都 火锅"]

    info = storage.info()
    assert info["backend"] == "mcp"
    assert info["configured_mode"] == "mcp-stdio"
    assert info["feedback_total"] == 1
    # 数据真的落到了 SQLite，不依赖会话进程存活
    stored = storage_store.StorageStore(tmp_path / "lunch.db", migrate=False)
    assert stored.feedback_count() == 1
    assert stored.read_daily_usage() == 2


def test_direct_mode_skips_mcp(monkeypatch, tmp_path):
    _use_tmp_env(monkeypatch, tmp_path, mcp="off")
    assert storage.backend() == ""  # 尚未访问过存储
    assert storage.read_daily_usage() == 0
    assert storage.backend() == "direct"
    assert storage.increment_daily_usage() == (True, 1)
    assert storage.add_feedback({"verdict": "up", "note": "直连"}) is True
    assert storage.read_daily_usage() == 1
    assert storage.list_feedback()[0]["note"] == "直连"
    info = storage.info()
    assert info["backend"] == "direct" and info["configured_mode"] == "direct"


def test_invalid_feedback_returns_false_without_writing(monkeypatch, tmp_path):
    _use_tmp_env(monkeypatch, tmp_path, mcp=None)
    assert storage.add_feedback({"verdict": "maybe"}) is False
    assert storage.list_feedback() == []


def test_missing_server_script_falls_back_to_sqlite(monkeypatch, tmp_path):
    _use_tmp_env(
        monkeypatch,
        tmp_path,
        mcp=None,
        AGENT_STORAGE_MCP_SCRIPT=str(tmp_path / "not_a_server.py"),
    )
    assert storage.add_feedback({"verdict": "down", "note": "降级也能存"}) is True
    assert storage.backend() == "fallback"
    assert storage.degraded_reason()
    assert storage.increment_daily_usage() == (True, 1)
    assert storage.read_daily_usage() == 1
    assert storage.list_feedback()[0]["note"] == "降级也能存"
    stored = storage_store.StorageStore(tmp_path / "lunch.db", migrate=False)
    assert stored.feedback_count() == 1 and stored.read_daily_usage() == 1


def test_broken_mcp_session_degrades_once(monkeypatch, tmp_path):
    _use_tmp_env(monkeypatch, tmp_path, mcp=None)
    calls = []

    class BrokenClient:
        def __init__(self, *args, **kwargs):
            self.closed = False

        def call(self, tool, arguments):
            calls.append(tool)
            raise storage.StorageMCPError("会话炸了")

        def close(self):
            self.closed = True

    monkeypatch.setattr(storage, "StorageMCPClient", BrokenClient)
    assert storage.add_feedback({"verdict": "up", "note": "降级"}) is True
    assert storage.backend() == "fallback"
    assert "会话炸了" in storage.degraded_reason()
    # 之后直接走 SQLite，不再反复撞坏掉的 MCP
    assert storage.increment_daily_usage() == (True, 1)
    assert storage.read_daily_usage() == 1
    assert calls == ["add_feedback"]
    assert storage.list_feedback()[0]["note"] == "降级"


def test_mcp_tool_business_error_does_not_degrade(monkeypatch, tmp_path):
    _use_tmp_env(monkeypatch, tmp_path, mcp=None)
    # 绕过门面校验，直接确认 Server 侧业务失败返回 {"ok": false} 而不是让会话挂掉
    payload = storage._mcp_json(
        "add_feedback", {"time": "2026-12-24T12:00:00+08:00", "verdict": "maybe"}
    )
    assert isinstance(payload, dict) and payload["ok"] is False
    assert "verdict" in payload["error"]
    assert storage.backend() == "mcp"
    assert storage.add_feedback({"verdict": "up", "note": "正常写入"}) is True
    assert storage.list_feedback()[0]["note"] == "正常写入"


# ---------- 页面端到端：经 MCP 写反馈 ----------


def test_app_feedback_goes_through_storage_mcp(monkeypatch, tmp_path):
    db_path = tmp_path / "lunch.db"

    def responder(messages, city, area):
        return "推荐 A 店。", [_llm_event()]

    calls = []

    def fake_run_agent(messages, city, area, **kwargs):
        calls.append({"city": city, "area": area})
        return responder(messages, city, area)

    monkeypatch.setattr(agent, "run_agent", fake_run_agent)
    _prepare_env(
        monkeypatch,
        AGENT_STORAGE_DB=str(db_path),
        AGENT_STORAGE_MCP="stdio",
    )
    app = AppTest.from_file(str(APP_PATH), default_timeout=30)
    app.run()
    app.text_input(key="auth_password").set_value(TEST_PASSWORD)
    app.button(key="auth_submit").click().run()
    app.chat_input[0].set_value("国贸 40 午饭").run()
    assert len(calls) == 1

    app.button(key="feedback_down").click().run()
    app.text_input(key="feedback_note").set_value("不好吃").run()
    app.button(key="feedback_submit").click().run()
    assert not app.exception
    assert any("已收到反馈" in item.value for item in app.caption)

    assert storage.backend() == "mcp"
    stored = storage_store.StorageStore(db_path, migrate=False)
    items = stored.list_feedback(limit=1)
    assert len(items) == 1
    assert items[0]["verdict"] == "down" and items[0]["note"] == "不好吃"
    assert items[0]["city"] == "北京"
    assert stored.read_daily_usage(datetime.now().strftime("%Y-%m-%d")) >= 1

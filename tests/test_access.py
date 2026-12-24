"""离线测试：访问密码、调用额度护栏与 secrets 桥接。"""

import atexit
import json
import shutil
import tempfile
import sqlite3
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import agent
import access
import storage_store
from streamlit.testing.v1 import AppTest

APP_PATH = Path(__file__).resolve().parent.parent / "app.py"
TEST_PASSWORD = "test-password"
_TEST_TMP = Path(tempfile.mkdtemp(prefix="lunch_access_test_"))
atexit.register(shutil.rmtree, _TEST_TMP, ignore_errors=True)


def _llm_event():
    return {
        "type": "llm",
        "step": 1,
        "ok": True,
        "duration_ms": 5,
        "finish_reason": "stop",
        "usage": {"total_tokens": 50},
    }


# ---------- 纯函数：access.py ----------


def test_sync_secrets_fills_missing_env_only():
    env = {"MIMO_API_KEY": "from-env"}
    secrets = {
        "MIMO_API_KEY": "from-secrets",
        "DEEPSEEK_API_KEY": "ds-secret",
        "APP_PASSWORD": "pw-secret",
        "AGENT_SESSION_LIMIT": "5",
        "UNKNOWN_KEY": "ignored",
        "EMPTY_VALUE": "   ",
    }

    applied = access.sync_secrets_to_env(secrets, env)

    assert env["MIMO_API_KEY"] == "from-env"  # 已有环境变量优先
    assert env["DEEPSEEK_API_KEY"] == "ds-secret"
    assert env["APP_PASSWORD"] == "pw-secret"
    assert env["AGENT_SESSION_LIMIT"] == "5"
    assert "UNKNOWN_KEY" not in env
    assert "EMPTY_VALUE" not in env
    assert "MIMO_API_KEY" not in applied
    assert "DEEPSEEK_API_KEY" in applied


def test_sync_secrets_tolerates_missing_keys():
    env = {}
    assert access.sync_secrets_to_env({}, env) == []
    assert env == {}


def test_missing_required_config_detects_empty_and_placeholder():
    assert access.missing_required_config({}) == ["MIMO_API_KEY", "DEEPSEEK_API_KEY"]
    assert access.missing_required_config(
        {"MIMO_API_KEY": "your_mimo_key_here", "DEEPSEEK_API_KEY": "real-key"}
    ) == ["MIMO_API_KEY"]
    assert access.missing_required_config(
        {"MIMO_API_KEY": "real-mimo", "DEEPSEEK_API_KEY": "real-ds"}
    ) == []


def test_check_password():
    assert access.check_password("秘密123", "秘密123") is True
    assert access.check_password("秘密123", "秘密124") is False
    assert access.check_password("", "") is False
    assert access.check_password("", "anything") is False
    assert access.check_password("pw", "") is False


def test_get_limits_defaults_and_overrides():
    assert access.get_limits({}) == {
        "session": access.DEFAULT_SESSION_LIMIT,
        "daily": access.DEFAULT_DAILY_LIMIT,
    }
    assert access.get_limits(
        {"AGENT_SESSION_LIMIT": "5", "AGENT_DAILY_LIMIT": "50"}
    ) == {"session": 5, "daily": 50}
    # 非法值退回默认
    assert access.get_limits(
        {"AGENT_SESSION_LIMIT": "0", "AGENT_DAILY_LIMIT": "abc"}
    ) == {"session": access.DEFAULT_SESSION_LIMIT, "daily": access.DEFAULT_DAILY_LIMIT}
    assert access.get_limits(
        {"AGENT_SESSION_LIMIT": "-3", "AGENT_DAILY_LIMIT": "2.5"}
    ) == {"session": access.DEFAULT_SESSION_LIMIT, "daily": access.DEFAULT_DAILY_LIMIT}


def test_debug_ui_enabled_only_env_flag():
    assert access.debug_ui_enabled({}) is False
    assert access.debug_ui_enabled({"AGENT_DEBUG_UI": "0"}) is False
    assert access.debug_ui_enabled({"AGENT_DEBUG_UI": "1"}) is True
    assert access.debug_ui_enabled({"AGENT_DEBUG_UI": "TRUE"}) is True


def test_daily_usage_roundtrip_and_date_reset(tmp_path):
    path = tmp_path / "usage.json"
    assert access.read_daily_usage(path, today="2026-12-18") == 0

    ok, count = access.increment_daily_usage(path, today="2026-12-18")
    assert ok is True and count == 1
    assert access.read_daily_usage(path, today="2026-12-18") == 1

    ok, count = access.increment_daily_usage(path, today="2026-12-18")
    assert ok is True and count == 2
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "date": "2026-12-18",
        "count": 2,
    }

    # 换一天自动从 0 开始
    assert access.read_daily_usage(path, today="2026-12-19") == 0
    ok, count = access.increment_daily_usage(path, today="2026-12-19")
    assert ok is True and count == 1


def test_daily_usage_handles_corrupt_file(tmp_path):
    path = tmp_path / "usage.json"
    path.write_text("not-json", encoding="utf-8")
    assert access.read_daily_usage(path, today="2026-12-18") == 0
    ok, count = access.increment_daily_usage(path, today="2026-12-18")
    assert ok is True and count == 1


def test_quota_block_reason_and_message():
    limits = {"session": 2, "daily": 5}
    assert access.quota_block_reason(0, 0, limits) == ""
    assert access.quota_block_reason(2, 0, limits) == "session"
    assert access.quota_block_reason(0, 5, limits) == "daily"
    # 两个都满时优先提示每日额度
    assert access.quota_block_reason(2, 5, limits) == "daily"

    assert "本会话" in access.quota_message("session", limits)
    assert "2 次" in access.quota_message("session", limits)
    assert "今天" in access.quota_message("daily", limits)
    assert "5 次" in access.quota_message("daily", limits)
    assert access.quota_message("", limits) == ""


# ---------- AppTest：页面门禁与额度拦截 ----------


def _base_env(monkeypatch, **overrides):
    monkeypatch.setattr("dotenv.load_dotenv", lambda *args, **kwargs: False)
    monkeypatch.setattr(
        "streamlit.runtime.secrets.Secrets.load_if_toml_exists", lambda self: False
    )
    monkeypatch.setenv("APP_PASSWORD", TEST_PASSWORD)
    monkeypatch.setenv("MIMO_API_KEY", "test-mimo-key")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")
    monkeypatch.setenv("AGENT_STORAGE_DB", str(_TEST_TMP / f"{uuid.uuid4().hex}.db"))
    monkeypatch.setenv("AGENT_STORAGE_MCP", "off")
    monkeypatch.delenv("AGENT_USAGE_PATH", raising=False)
    monkeypatch.delenv("AGENT_FEEDBACK_PATH", raising=False)
    monkeypatch.delenv("AGENT_STORAGE_MCP_URL", raising=False)
    monkeypatch.delenv("AGENT_STORAGE_MCP_SCRIPT", raising=False)
    monkeypatch.delenv("AGENT_SESSION_LIMIT", raising=False)
    monkeypatch.delenv("AGENT_DAILY_LIMIT", raising=False)
    monkeypatch.delenv("AGENT_DEBUG_UI", raising=False)
    for key, value in overrides.items():
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, str(value))


def _make_app(monkeypatch, responder, login=True, **env):
    calls = []

    def fake_run_agent(messages, city, area, **kwargs):
        calls.append(
            {"messages": [dict(item) for item in messages], "city": city, "area": area}
        )
        return responder(messages, city, area)

    monkeypatch.setattr(agent, "run_agent", fake_run_agent)
    _base_env(monkeypatch, **env)
    app = AppTest.from_file(str(APP_PATH), default_timeout=20)
    app.run()
    if login and "auth_password" in [item.key for item in app.text_input]:
        app.text_input(key="auth_password").set_value(TEST_PASSWORD)
        app.button(key="auth_submit").click().run()
    return app, calls


def test_password_gate_blocks_until_correct_password(monkeypatch):
    app, calls = _make_app(
        monkeypatch,
        lambda m, c, a: ("推荐老张面馆。", [_llm_event()]),
        login=False,
    )

    # 未登录：只有密码框，看不到聊天输入和侧边栏
    assert not app.exception
    assert len(app.chat_input) == 0
    assert "auth_password" in [item.key for item in app.text_input]
    assert app.session_state["authed"] is False

    # 密码错误：报错且仍被拦在门外
    app.text_input(key="auth_password").set_value("wrong-password")
    app.button(key="auth_submit").click().run()
    assert not app.exception
    assert any("密码不对" in item.value for item in app.error)
    assert len(app.chat_input) == 0
    assert app.session_state["authed"] is False

    # 密码正确：进入主界面，可以正常提问
    app.text_input(key="auth_password").set_value(TEST_PASSWORD)
    app.button(key="auth_submit").click().run()
    assert not app.exception
    assert app.session_state["authed"] is True
    assert len(app.chat_input) == 1
    assert not any("密码不对" in item.value for item in app.error)

    app.chat_input[0].set_value("国贸 30 午饭").run()
    assert len(calls) == 1
    assert app.session_state["messages"][-1] == {
        "role": "assistant",
        "content": "推荐老张面馆。",
    }


def test_missing_password_shows_config_error(monkeypatch):
    app, calls = _make_app(
        monkeypatch,
        lambda m, c, a: ("不应调用", []),
        APP_PASSWORD=None,
    )

    assert not app.exception
    assert any("APP_PASSWORD" in item.value for item in app.error)
    assert len(app.chat_input) == 0
    assert calls == []


def test_missing_api_key_shows_config_error_after_login(monkeypatch):
    app, calls = _make_app(
        monkeypatch,
        lambda m, c, a: ("不应调用", []),
        MIMO_API_KEY=None,
    )

    assert not app.exception
    assert any("MIMO_API_KEY" in item.value for item in app.error)
    assert len(app.chat_input) == 0
    assert calls == []


def test_session_limit_blocks_extra_calls(monkeypatch):
    app, calls = _make_app(
        monkeypatch,
        lambda m, c, a: ("推荐老张面馆。", [_llm_event()]),
        AGENT_SESSION_LIMIT="2",
        AGENT_DAILY_LIMIT="100",
    )

    app.chat_input[0].set_value("国贸 30 午饭").run()
    app.chat_input[0].set_value("国贸 40 午饭").run()
    assert len(calls) == 2
    assert app.session_state["quota_session_used"] == 2

    # 第三次：被拦下，不调用 Agent，也不把这条消息写进历史
    app.chat_input[0].set_value("国贸 50 午饭").run()
    assert not app.exception
    assert len(calls) == 2
    assert any("本会话" in item.value and "2 次" in item.value for item in app.warning)
    assert len(app.session_state["messages"]) == 4
    assert any("本会话剩余 0 次" in item.value for item in app.caption)


def test_daily_limit_blocks_across_sessions(monkeypatch):
    db_path = _TEST_TMP / f"daily_{uuid.uuid4().hex}.db"
    store = storage_store.StorageStore(db_path, migrate=False)

    app1, calls1 = _make_app(
        monkeypatch,
        lambda m, c, a: ("推荐老张面馆。", [_llm_event()]),
        AGENT_SESSION_LIMIT="10",
        AGENT_DAILY_LIMIT="1",
        AGENT_STORAGE_DB=str(db_path),
    )
    app1.chat_input[0].set_value("国贸 30 午饭").run()
    assert len(calls1) == 1
    assert store.read_daily_usage() == 1

    # 第二个浏览器会话（新的 AppTest / 新的 session_state）也会被当天总额度拦住
    app2, calls2 = _make_app(
        monkeypatch,
        lambda m, c, a: ("不应调用", []),
        AGENT_SESSION_LIMIT="10",
        AGENT_DAILY_LIMIT="1",
        AGENT_STORAGE_DB=str(db_path),
    )
    app2.chat_input[0].set_value("国贸 30 午饭").run()
    assert not app2.exception
    assert calls2 == []
    assert any("今天" in item.value and "1 次" in item.value for item in app2.warning)
    assert app2.session_state["messages"] == []


def test_yesterdays_usage_does_not_count_today(monkeypatch, tmp_path):
    db_path = tmp_path / "lunch.db"
    store = storage_store.StorageStore(db_path, migrate=False)
    yesterday = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    # 昨天已经用满 999 次：写进昨天的行，今天重新从 0 计
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO usage(day, count) VALUES (?, ?)", (yesterday, 999)
        )
    assert store.read_daily_usage() == 0

    app, calls = _make_app(
        monkeypatch,
        lambda m, c, a: ("推荐老张面馆。", [_llm_event()]),
        AGENT_SESSION_LIMIT="10",
        AGENT_DAILY_LIMIT="1",
        AGENT_STORAGE_DB=str(db_path),
    )
    app.chat_input[0].set_value("国贸 30 午饭").run()
    assert len(calls) == 1
    assert store.read_daily_usage() == 1
    assert store.read_daily_usage(yesterday) == 999


def test_failed_call_still_consumes_quota(monkeypatch):
    def responder(messages, city, area):
        raise agent.AgentError("搜索服务不可用：余额不足。", trace=[])

    app, calls = _make_app(monkeypatch, responder, AGENT_SESSION_LIMIT="1")

    app.chat_input[0].set_value("国贸 30 午饭").run()
    assert len(calls) == 1
    assert any("搜索服务不可用" in item.value for item in app.error)
    assert app.session_state["quota_session_used"] == 1

    app.chat_input[0].set_value("国贸 40 午饭").run()
    assert len(calls) == 1
    assert any("本会话" in item.value for item in app.warning)


def test_regenerate_blocked_by_quota_keeps_old_answer(monkeypatch):
    counter = {"n": 0}

    def responder(messages, city, area):
        counter["n"] += 1
        return f"第 {counter['n']} 次回答。", [_llm_event()]

    app, calls = _make_app(monkeypatch, responder, AGENT_SESSION_LIMIT="1")

    app.chat_input[0].set_value("国贸 30 午饭").run()
    assert len(calls) == 1
    assert app.session_state["messages"][-1] == {
        "role": "assistant",
        "content": "第 1 次回答。",
    }

    app.button(key="regenerate_turn").click().run()
    assert not app.exception
    assert len(calls) == 1
    assert any("本会话" in item.value for item in app.warning)
    # 旧回答没有被删掉，消息仍然是一问一答
    assert app.session_state["messages"] == [
        {"role": "user", "content": "国贸 30 午饭"},
        {"role": "assistant", "content": "第 1 次回答。"},
    ]

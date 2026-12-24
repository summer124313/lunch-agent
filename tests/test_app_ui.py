"""离线测试：用 Streamlit 的 AppTest 跑 app.py，不启动服务器、不联网。"""

import atexit
import json
import shutil
import tempfile
import uuid
from pathlib import Path

import agent
import storage_store
import tools
from streamlit.testing.v1 import AppTest

APP_PATH = Path(__file__).resolve().parent.parent / "app.py"
TEST_PASSWORD = "test-password"
_TEST_TMP = Path(tempfile.mkdtemp(prefix="lunch_app_test_"))
atexit.register(shutil.rmtree, _TEST_TMP, ignore_errors=True)


def _llm_event(**overrides):
    event = {
        "type": "llm",
        "step": 1,
        "ok": True,
        "duration_ms": 12,
        "finish_reason": "stop",
        "usage": {"total_tokens": 120},
    }
    event.update(overrides)
    return event


def _tool_event(query="北京 国贸 午饭", ok=True, **overrides):
    event = {
        "type": "tool",
        "step": 1,
        "ok": ok,
        "duration_ms": 8,
        "name": "web_search",
        "query": query,
        "result": "搜索结果原文",
    }
    event.update(overrides)
    return event


def _prepare_env(monkeypatch, **overrides):
    """隔离测试环境：固定测试密码/假 key/独立额度文件，并阻止读取真实 .env。"""
    monkeypatch.setattr("dotenv.load_dotenv", lambda *args, **kwargs: False)
    monkeypatch.setattr(
        "streamlit.runtime.secrets.Secrets.load_if_toml_exists", lambda self: False
    )
    monkeypatch.setenv("APP_PASSWORD", TEST_PASSWORD)
    monkeypatch.setenv("MIMO_API_KEY", "test-mimo-key")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")
    # 每条用例独立 SQLite；界面测试走直连模式，避免每条用例起一次 stdio MCP 子进程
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


def _login(app, password=TEST_PASSWORD):
    app.run()
    if "auth_password" in [item.key for item in app.text_input]:
        app.text_input(key="auth_password").set_value(password)
        app.button(key="auth_submit").click().run()
    return app


def _app_from_source(script, **kwargs):
    """按 UTF-8 写临时文件再加载，避开 AppTest.from_string 的编码坑。

    Streamlit 1.37 的 from_string 内部用系统默认编码写临时文件；
    Windows 中文环境默认 GBK，源码里的 emoji 会直接 UnicodeEncodeError。
    """
    script_path = _TEST_TMP / f"app_{uuid.uuid4().hex}.py"
    script_path.write_text(script, encoding="utf-8")
    return AppTest.from_file(str(script_path), **kwargs)


def _make_app(monkeypatch, responder, **env_overrides):
    """responder(messages, city, area) -> (answer, trace)；也可以直接抛异常。"""
    calls = []

    def fake_run_agent(messages, city, area, **kwargs):
        calls.append(
            {"messages": [dict(item) for item in messages], "city": city, "area": area}
        )
        return responder(messages, city, area)

    monkeypatch.setattr(agent, "run_agent", fake_run_agent)
    _prepare_env(monkeypatch, **env_overrides)
    app = AppTest.from_file(str(APP_PATH), default_timeout=20)
    _login(app)
    return app, calls


def test_home_shows_welcome_and_sample_prompts(monkeypatch):
    app, calls = _make_app(monkeypatch, lambda m, c, a: ("不应调用", []))

    app.run()

    assert not app.exception
    assert calls == []
    assert app.session_state["messages"] == []
    assert any("示例直接开始" in item.value for item in app.markdown)
    assert any("lunch-hero" in item.value for item in app.markdown)
    keys = [button.key for button in app.button]
    assert {"sample_0", "sample_1", "sample_2"} <= set(keys)
    assert "retry_turn" not in keys
    # 调试工具默认隐藏，普通用户看不到
    assert not any("测试 MiMo 连接" in button.label for button in app.button)


def test_sample_click_sends_prompt_and_shows_deduped_search_caption(monkeypatch):
    def responder(messages, city, area):
        return "推荐老张面馆。", [
            _tool_event(query="国贸 午饭"),
            _tool_event(query="国贸 午饭"),
            _tool_event(query="国贸 不辣 50"),
            _llm_event(),
        ]

    app, calls = _make_app(monkeypatch, responder)
    app.run()
    app.text_input(key="area").set_value("国贸").run()
    app.button(key="sample_0").click().run()

    assert not app.exception
    assert len(calls) == 1
    assert calls[0]["city"] == "北京"
    assert calls[0]["area"] == "国贸"
    assert calls[0]["messages"] == [
        {"role": "user", "content": "附近 50 块以内，不吃辣，想吃饭"}
    ]
    assert app.session_state["messages"] == [
        {"role": "user", "content": "附近 50 块以内，不吃辣，想吃饭"},
        {"role": "assistant", "content": "推荐老张面馆。"},
    ]
    assert any("推荐老张面馆。" in item.value for item in app.markdown)
    search_captions = [item.value for item in app.caption if "本次查询" in item.value]
    assert search_captions == ["🔎 本次查询：`国贸 午饭` ｜ `国贸 不辣 50`"]
    # 对话开始后，欢迎引导和示例按钮不再显示
    assert not any("示例直接开始" in item.value for item in app.markdown)


def test_chat_input_sends_prompt(monkeypatch):
    def responder(messages, city, area):
        return "推荐 A 店。", [_llm_event()]

    app, calls = _make_app(monkeypatch, responder)
    app.run()
    app.chat_input[0].set_value("国贸 40 午饭").run()

    assert not app.exception
    assert len(calls) == 1
    assert app.session_state["messages"] == [
        {"role": "user", "content": "国贸 40 午饭"},
        {"role": "assistant", "content": "推荐 A 店。"},
    ]
    assert any("推荐 A 店。" in item.value for item in app.markdown)


def test_agent_error_shows_message_and_retry_reuses_last_user(monkeypatch):
    state = {"fail": True}

    def responder(messages, city, area):
        if state["fail"]:
            raise agent.AgentError("搜索服务不可用：余额不足。", trace=[])
        return "重试成功，推荐 A 店。", [_llm_event()]

    app, calls = _make_app(monkeypatch, responder)
    app.run()
    app.chat_input[0].set_value("国贸 40 午饭").run()

    assert not app.exception
    assert any("搜索服务不可用" in item.value for item in app.error)
    assert app.session_state["messages"] == [{"role": "user", "content": "国贸 40 午饭"}]
    assert "retry_turn" in [button.key for button in app.button]

    state["fail"] = False
    app.button(key="retry_turn").click().run()

    assert not app.exception
    assert len(calls) == 2
    # 重试复用最后一条 user，不重复追加 user 消息
    assert calls[1]["messages"] == [{"role": "user", "content": "国贸 40 午饭"}]
    assert app.session_state["messages"] == [
        {"role": "user", "content": "国贸 40 午饭"},
        {"role": "assistant", "content": "重试成功，推荐 A 店。"},
    ]
    assert any("重试成功" in item.value for item in app.markdown)


def test_empty_answer_shows_warning_and_retry(monkeypatch):
    app, calls = _make_app(monkeypatch, lambda m, c, a: ("", []))
    app.run()
    app.chat_input[0].set_value("国贸 40 午饭").run()

    assert not app.exception
    assert any("没有拿到回答" in item.value for item in app.warning)
    assert "retry_turn" in [button.key for button in app.button]
    assert app.session_state["messages"] == [{"role": "user", "content": "国贸 40 午饭"}]


def test_unexpected_error_shows_generic_message_and_retry(monkeypatch):
    def responder(messages, city, area):
        raise RuntimeError("boom")

    app, calls = _make_app(monkeypatch, responder)
    app.run()
    app.chat_input[0].set_value("国贸 40 午饭").run()

    assert not app.exception
    assert any("服务暂时不可用" in item.value for item in app.error)
    assert "retry_turn" in [button.key for button in app.button]


def test_no_search_trace_shows_no_search_caption(monkeypatch):
    def responder(messages, city, area):
        return "老王面馆暂未查到营业时间。", [_llm_event()]

    app, calls = _make_app(monkeypatch, responder)
    app.run()
    app.chat_input[0].set_value("第二家营业到几点").run()

    assert not app.exception
    captions = [item.value for item in app.caption if "没有调用搜索" in item.value]
    assert captions == ["🔎 本次回答没有调用搜索或地图工具（基于已有对话）。"]


def test_failure_survives_rerun_and_clears_after_new_prompt(monkeypatch):
    state = {"fail": True}

    def responder(messages, city, area):
        if state["fail"]:
            raise agent.AgentError("搜索服务不可用：余额不足。", trace=[])
        return "推荐 B 店。", [_llm_event()]

    app, calls = _make_app(monkeypatch, responder)
    app.run()
    app.chat_input[0].set_value("国贸 40 午饭").run()
    assert any("搜索服务不可用" in item.value for item in app.error)

    # 普通 rerun（改偏好但不切位置）后，错误提示和重试按钮仍然在，不会因为刷新丢失
    app.number_input(key="pref_budget").set_value(30).run()
    assert not app.exception
    assert any("搜索服务不可用" in item.value for item in app.error)
    assert "retry_turn" in [button.key for button in app.button]

    # 不点重试、直接发新问题：旧错误消失，正常回答
    state["fail"] = False
    app.chat_input[0].set_value("国贸 30 面馆").run()
    assert not app.exception
    assert not app.error
    assert "retry_turn" not in [button.key for button in app.button]
    assert any("推荐 B 店。" in item.value for item in app.markdown)
    assert app.session_state["messages"][-1] == {"role": "assistant", "content": "推荐 B 店。"}


def test_clear_chat_resets_messages_and_shows_welcome(monkeypatch):
    def responder(messages, city, area):
        return "推荐 A 店。", [_llm_event()]

    app, calls = _make_app(monkeypatch, responder)
    app.run()
    app.button(key="sample_0").click().run()
    assert app.session_state["messages"]

    app.button(key="clear_chat").click().run()

    assert not app.exception
    assert app.session_state["messages"] == []
    assert any("示例直接开始" in item.value for item in app.markdown)


def test_long_prompt_is_rejected_without_calling_agent(monkeypatch):
    app, calls = _make_app(monkeypatch, lambda m, c, a: ("不应调用", []))
    app.run()
    app.chat_input[0].set_value("饭" * 201).run()

    assert not app.exception
    assert calls == []
    assert app.session_state["messages"] == []
    assert any("最多 200 字" in item.value for item in app.warning)


def test_blank_prompt_shows_hint_without_calling_agent(monkeypatch):
    app, calls = _make_app(monkeypatch, lambda m, c, a: ("不应调用", []))
    app.run()
    app.chat_input[0].set_value("   ").run()

    assert not app.exception
    assert calls == []
    assert app.session_state["messages"] == []
    assert any("请输入具体需求" in item.value for item in app.warning)


def test_preference_button_builds_prompt_from_budget_and_taboo(monkeypatch):
    def responder(messages, city, area):
        return "推荐 A 店。", [_llm_event()]

    app, calls = _make_app(monkeypatch, responder)
    app.run()
    app.number_input(key="pref_budget").set_value(50).run()
    app.text_input(key="pref_taboo").set_value("不吃辣").run()
    app.button(key="pref_recommend").click().run()

    assert not app.exception
    assert len(calls) == 1
    expected = "帮我推荐午饭：预算 50 元以内，不吃辣。"
    assert calls[0]["messages"] == [{"role": "user", "content": expected}]
    assert app.session_state["messages"] == [
        {"role": "user", "content": expected},
        {"role": "assistant", "content": "推荐 A 店。"},
    ]


def test_preference_button_with_only_taboo(monkeypatch):
    app, calls = _make_app(monkeypatch, lambda m, c, a: ("推荐 A 店。", [_llm_event()]))
    app.run()
    app.text_input(key="pref_taboo").set_value("不要香菜").run()
    app.button(key="pref_recommend").click().run()

    assert not app.exception
    assert len(calls) == 1
    assert calls[0]["messages"] == [
        {"role": "user", "content": "帮我推荐午饭：不要香菜。"}
    ]


def test_preference_button_with_only_budget(monkeypatch):
    app, calls = _make_app(monkeypatch, lambda m, c, a: ("推荐 A 店。", [_llm_event()]))
    app.run()
    app.number_input(key="pref_budget").set_value(40).run()
    app.button(key="pref_recommend").click().run()

    assert not app.exception
    assert len(calls) == 1
    assert calls[0]["messages"] == [
        {"role": "user", "content": "帮我推荐午饭：预算 40 元以内。"}
    ]


def test_regenerate_replaces_last_answer(monkeypatch):
    counter = {"n": 0}

    def responder(messages, city, area):
        counter["n"] += 1
        return f"第 {counter['n']} 次回答。", [_llm_event()]

    app, calls = _make_app(monkeypatch, responder)
    app.run()
    app.chat_input[0].set_value("国贸 40 午饭").run()
    assert app.session_state["messages"] == [
        {"role": "user", "content": "国贸 40 午饭"},
        {"role": "assistant", "content": "第 1 次回答。"},
    ]
    assert "regenerate_turn" in [button.key for button in app.button]

    app.button(key="regenerate_turn").click().run()

    assert not app.exception
    assert len(calls) == 2
    # 重新生成时传的是原始 user，旧 assistant 已被移除
    assert calls[1]["messages"] == [{"role": "user", "content": "国贸 40 午饭"}]
    assert app.session_state["messages"] == [
        {"role": "user", "content": "国贸 40 午饭"},
        {"role": "assistant", "content": "第 2 次回答。"},
    ]
    assert not any("第 1 次回答" in item.value for item in app.markdown)
    assert any("第 2 次回答" in item.value for item in app.markdown)


def test_regenerate_failure_removes_old_answer_and_offers_retry(monkeypatch):
    state = {"fail": False}

    def responder(messages, city, area):
        if state["fail"]:
            raise agent.AgentError("搜索服务不可用：余额不足。", trace=[])
        return "第一次回答。", [_llm_event()]

    app, calls = _make_app(monkeypatch, responder)
    app.run()
    app.chat_input[0].set_value("国贸 40 午饭").run()

    state["fail"] = True
    app.button(key="regenerate_turn").click().run()

    assert not app.exception
    assert any("搜索服务不可用" in item.value for item in app.error)
    assert app.session_state["messages"] == [{"role": "user", "content": "国贸 40 午饭"}]
    assert "retry_turn" in [button.key for button in app.button]


def test_location_change_clears_conversation(monkeypatch):
    def responder(messages, city, area):
        return "推荐 A 店。", [_llm_event()]

    app, calls = _make_app(monkeypatch, responder)
    app.run()
    app.text_input(key="area").set_value("国贸").run()
    app.chat_input[0].set_value("50 以内").run()
    assert len(calls) == 1
    assert app.session_state["messages"]

    app.text_input(key="area").set_value("三里屯").run()

    assert not app.exception
    assert len(calls) == 1  # 切位置只清空，不会重新调用模型
    assert app.session_state["messages"] == []
    assert any("已为你清空对话" in item.value for item in app.info)
    assert any("示例直接开始" in item.value for item in app.markdown)


def test_city_banner_changes_with_city(monkeypatch):
    app, _calls = _make_app(monkeypatch, lambda m, c, a: ("不应调用", []))
    app.run()
    beijing_hero = next(
        item.value for item in app.markdown if item.value.startswith('<div class="lunch-hero"')
    )
    assert "当前位置：北京" in beijing_hero
    assert "data:image/jpeg;base64," in beijing_hero

    app.text_input(key="city").set_value("上海").run()
    shanghai_hero = next(
        item.value for item in app.markdown if item.value.startswith('<div class="lunch-hero"')
    )
    assert "当前位置：上海" in shanghai_hero
    assert "data:image/jpeg;base64," in shanghai_hero
    assert shanghai_hero != beijing_hero


def test_debug_tools_shown_only_with_flag(monkeypatch):
    app, _calls = _make_app(monkeypatch, lambda m, c, a: ("不应调用", []))
    app.run()
    assert not any("测试 MiMo 连接" in button.label for button in app.button)

    _prepare_env(monkeypatch)
    monkeypatch.setenv("AGENT_DEBUG_UI", "1")
    debug_app = _app_from_source(
        APP_PATH.read_text(encoding="utf-8"), default_timeout=20
    )
    _login(debug_app)
    assert any("测试 MiMo 连接" in button.label for button in debug_app.button)


def test_structured_answer_renders_recommendation_cards(monkeypatch):
    answer = (
        "按你的要求挑了 3 家：\n\n"
        "**1. 谷田稻香·砂锅菜（IFC国际财源中心店）**\n"
        "- 人均：约 33 元\n"
        "- 评分：4.1 分\n"
        "- 主打：现煲瓦锅饭、番茄牛腩煲\n"
        "- 理由：砂锅配米饭，不辣很下饭。\n"
        "- 缺点：饭点人多要拼桌。\n\n"
        "**2. 桃园眷村（国贸商城店）**\n"
        "- 人均：约 25–50 元\n"
        "- 主打：肉臊饭团、咸豆浆\n"
        "- 理由：地铁出来就到。\n\n"
        "**3. 面条小馆**\n"
        "- 人均：约 30 元\n"
        "- 理由：平价管饱。\n\n"
        "**今天最推荐：谷田稻香**——最符合你的预算。"
    )

    app, _calls = _make_app(monkeypatch, lambda m, c, a: (answer, [_llm_event()]))
    app.run()
    app.chat_input[0].set_value("50 以内不吃辣").run()

    assert not app.exception
    rendered = "\n".join(item.value for item in app.markdown)
    assert rendered.count('class="lunch-card"') == 3
    assert "谷田稻香·砂锅菜（IFC国际财源中心店）" in rendered
    assert "💰 人均：约 33 元" in rendered
    assert "⭐ 评分：4.1 分" in rendered
    assert "🍽 主打" in rendered
    assert "⚠️ 缺点" in rendered
    outro = next(item.value for item in app.markdown if 'class="lunch-outro"' in item.value)
    assert "今天最推荐" in outro and "<strong>今天最推荐" in outro
    assert "今天最推荐" not in next(
        item.value for item in app.markdown if "桃园眷村" in item.value
    )
    # 卡片只做展示，存进历史的仍然是原文，导出/重放不受影响
    assert app.session_state["messages"][-1]["content"] == answer


def test_answer_without_rating_does_not_show_rating_badge(monkeypatch):
    answer = (
        "**1. 老王面馆**\n"
        "- 人均：约 28 元\n"
        "- 理由：便宜管饱。\n\n"
        "**2. 小李快餐**\n"
        "- 人均：约 25 元\n"
        "- 理由：出餐快。"
    )
    app, _calls = _make_app(monkeypatch, lambda m, c, a: (answer, [_llm_event()]))
    app.run()
    app.chat_input[0].set_value("30 以内").run()

    assert not app.exception
    rendered = "\n".join(item.value for item in app.markdown)
    assert rendered.count('class="lunch-card"') == 2
    assert "⭐" not in rendered  # 答案里没有评分，界面不会自己编一个


def test_feedback_flow_writes_storage(monkeypatch, tmp_path):
    db_file = tmp_path / "lunch.db"
    store = storage_store.StorageStore(db_file, migrate=False)

    def responder(messages, city, area):
        return "推荐 A 店。", [_llm_event()]

    app, _calls = _make_app(
        monkeypatch, responder, AGENT_STORAGE_DB=str(db_file)
    )
    app.run()
    app.chat_input[0].set_value("国贸 40 午饭").run()
    assert "feedback_up" in [button.key for button in app.button]

    app.button(key="feedback_up").click().run()
    assert not app.exception
    app.text_input(key="feedback_note").set_value("推荐很准").run()
    app.button(key="feedback_submit").click().run()

    assert not app.exception
    items = store.list_feedback(limit=5)
    assert len(items) == 1
    record = items[0]
    assert record["verdict"] == "up"
    assert record["note"] == "推荐很准"
    assert record["city"] == "北京"
    assert record["prompt"] == "国贸 40 午饭"
    assert record["answer"] == "推荐 A 店。"
    assert any("已收到反馈" in item.value for item in app.caption)


def test_app_refreshes_module_config_on_rerun(monkeypatch):
    """云端改 Secrets 后页面只 rerun 不重启进程，agent/tools 也应拿到新 key。"""
    app, _calls = _make_app(monkeypatch, lambda m, c, a: ("不应调用", []))
    assert agent.MIMO_API_KEY == "test-mimo-key"

    # 模拟云端：模块里还是导入时的旧值，后台改完 Secrets 后 Streamlit 触发 rerun
    monkeypatch.setattr(agent, "MIMO_API_KEY", "")
    monkeypatch.setattr(tools, "DEEPSEEK_API_KEY", "")
    monkeypatch.setenv("MIMO_API_KEY", "rotated-mimo-key")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "rotated-deepseek-key")

    app.run()

    assert not app.exception
    assert agent.MIMO_API_KEY == "rotated-mimo-key"
    assert tools.DEEPSEEK_API_KEY == "rotated-deepseek-key"


def test_refresh_config_reads_env_and_keeps_defaults(monkeypatch):
    monkeypatch.setattr(agent, "MIMO_API_KEY", agent.MIMO_API_KEY)
    monkeypatch.setattr(agent, "MIMO_BASE_URL", agent.MIMO_BASE_URL)
    monkeypatch.setattr(agent, "MIMO_MODEL", agent.MIMO_MODEL)
    monkeypatch.setattr(tools, "DEEPSEEK_API_KEY", tools.DEEPSEEK_API_KEY)
    monkeypatch.setattr(tools, "DEEPSEEK_SEARCH_URL", tools.DEEPSEEK_SEARCH_URL)
    monkeypatch.setenv("MIMO_BASE_URL", "https://example.test/v2/")
    monkeypatch.setenv("MIMO_MODEL", "custom-model")
    monkeypatch.delenv("DEEPSEEK_SEARCH_URL", raising=False)

    agent.refresh_config()
    tools.refresh_config()

    assert agent.MIMO_BASE_URL == "https://example.test/v2"
    assert agent.MIMO_MODEL == "custom-model"
    assert tools.DEEPSEEK_SEARCH_URL == "https://api.deepseek.com/v1/tools/search"

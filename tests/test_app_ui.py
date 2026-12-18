"""离线测试：用 Streamlit 的 AppTest 跑 app.py，不启动服务器、不联网。"""

from pathlib import Path

import agent
from streamlit.testing.v1 import AppTest

APP_PATH = Path(__file__).resolve().parent.parent / "app.py"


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


def _make_app(monkeypatch, responder):
    """responder(messages, city, area) -> (answer, trace)；也可以直接抛异常。"""
    calls = []

    def fake_run_agent(messages, city, area, **kwargs):
        calls.append(
            {"messages": [dict(item) for item in messages], "city": city, "area": area}
        )
        return responder(messages, city, area)

    monkeypatch.setattr(agent, "run_agent", fake_run_agent)
    app = AppTest.from_file(str(APP_PATH), default_timeout=20)
    return app, calls


def test_home_shows_welcome_and_sample_prompts(monkeypatch):
    app, calls = _make_app(monkeypatch, lambda m, c, a: ("不应调用", []))

    app.run()

    assert not app.exception
    assert calls == []
    assert app.session_state["messages"] == []
    assert any("示例直接开始" in item.value for item in app.info)
    keys = [button.key for button in app.button]
    assert {"sample_0", "sample_1", "sample_2"} <= set(keys)
    assert "retry_turn" not in keys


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
        {"role": "user", "content": "国贸附近 50 块以内，不吃辣，想吃饭"}
    ]
    assert app.session_state["messages"] == [
        {"role": "user", "content": "国贸附近 50 块以内，不吃辣，想吃饭"},
        {"role": "assistant", "content": "推荐老张面馆。"},
    ]
    assert any("推荐老张面馆。" in item.value for item in app.markdown)
    search_captions = [item.value for item in app.caption if "本次搜索" in item.value]
    assert search_captions == ["🔎 本次搜索：`国贸 午饭` ｜ `国贸 不辣 50`"]
    # 对话开始后，欢迎引导和示例按钮不再显示
    assert not any("示例直接开始" in item.value for item in app.info)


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
    assert captions == ["🔎 本次回答没有调用搜索（基于已有对话）。"]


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

    # 普通 rerun（改商圈）后，错误提示和重试按钮仍然在，不会因为刷新丢失
    app.text_input(key="area").set_value("国贸").run()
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
    assert any("示例直接开始" in item.value for item in app.info)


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

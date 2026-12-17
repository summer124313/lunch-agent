"""必搜兜底：一次成功搜索都没有时，不允许直接给出具体店铺推荐。

覆盖：提醒后补搜、提醒后仍不搜的诚实兜底、拒绝/追问不被误拦、
多轮历史回答不被误拦、强制收尾阶段同样拦截。
"""

import json

import pytest

import agent

FABRICATED = (
    "1. 甲店：人均 45 元，家常菜，推荐理由是离国贸近。\n"
    "2. 乙店：人均 30 元，面馆，推荐理由是出餐快。\n"
    "今天最推荐甲店。"
)


def _search_reply(query="北京 国贸 午饭"):
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": "call_1",
            "type": "function",
            "function": {
                "name": "web_search",
                "arguments": json.dumps({"query": query}, ensure_ascii=False),
            },
        }],
    }


def test_zero_search_recommendation_triggers_reminder_then_search(monkeypatch):
    calls, searched = [], []
    replies = [
        ({"role": "assistant", "content": FABRICATED}, {"finish_reason": "stop", "usage": {}}),
        (_search_reply(), {"finish_reason": "tool_calls", "usage": {}}),
        ({"role": "assistant", "content": FABRICATED}, {"finish_reason": "stop", "usage": {}}),
    ]

    def fake_mimo(messages, tools=None):
        calls.append({"messages": list(messages), "tools": tools})
        return replies[len(calls) - 1]

    def fake_search(query, count=5):
        searched.append(query)
        return "真实结果：甲店 人均 45 元"

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", fake_search)

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "国贸 50 以内 不辣"}], city="北京", area="国贸"
    )

    assert answer == FABRICATED
    assert searched == ["北京 国贸 午饭"]
    assert len(calls) == 3
    # 提醒前补了一条 assistant 过渡，再追加 user 提醒；提醒时仍然带着搜索工具
    assert calls[1]["messages"][-1] == {
        "role": "user",
        "content": agent.SEARCH_FIRST_REMINDER,
    }
    assert calls[1]["messages"][-2] == {
        "role": "assistant",
        "content": agent.SEARCH_FIRST_TRANSITION,
    }
    assert calls[1]["tools"] == [agent.SEARCH_TOOL]
    assert [e["type"] for e in trace] == ["llm", "llm", "tool", "llm"]


def test_zero_search_recommendation_after_reminder_returns_honest_fallback(monkeypatch):
    calls = []

    def fake_mimo(messages, tools=None):
        calls.append({"messages": list(messages), "tools": tools})
        return {"role": "assistant", "content": FABRICATED}, {"finish_reason": "stop", "usage": {}}

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", lambda query, count=5: "不应该搜索")

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "国贸 50 以内 不辣"}], city="北京", area="国贸"
    )

    assert answer == agent.UNVERIFIED_HINT
    assert len(calls) == 2  # 第一次编推荐 → 提醒一次；仍不搜 → 诚实兜底
    assert calls[1]["messages"][-1]["content"] == agent.SEARCH_FIRST_REMINDER
    assert all(e["type"] != "tool" for e in trace)


@pytest.mark.parametrize(
    "reply",
    [
        "不好意思，我只能帮您推荐午餐哦～请告诉我预算、口味或人数。",
        "1. 预算：大概人均多少？\n2. 口味/菜系？\n3. 人数？",
    ],
)
def test_zero_search_refusal_or_clarifying_question_is_not_blocked(monkeypatch, reply):
    calls = []

    def fake_mimo(messages, tools=None):
        calls.append({"messages": list(messages), "tools": tools})
        return {"role": "assistant", "content": reply}, {"finish_reason": "stop", "usage": {}}

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", lambda query, count=5: "不应该搜索")

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "中午吃什么"}], city="北京", area="国贸"
    )

    assert answer == reply
    assert len(calls) == 1
    assert [e["type"] for e in trace] == ["llm"]


def test_multi_turn_history_answer_is_not_blocked(monkeypatch):
    calls = []
    reply = "第二家（乙店，面馆）人均 45 元，历史里没写营业时间，无法确认，建议电话确认。"

    def fake_mimo(messages, tools=None):
        calls.append({"messages": list(messages), "tools": tools})
        return {"role": "assistant", "content": reply}, {"finish_reason": "stop", "usage": {}}

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", lambda query, count=5: "不应该搜索")

    history = [
        {"role": "user", "content": "中午 50 以内，不辣，推荐 3 家。"},
        {"role": "assistant", "content": "1. 甲店 2. 乙店 3. 丙店"},
        {"role": "user", "content": "刚才的第二家，晚上营业到几点？"},
    ]
    answer, trace = agent.run_agent(history, city="北京", area="国贸")

    assert answer == reply
    assert len(calls) == 1
    assert [e["type"] for e in trace] == ["llm"]


def test_wrapup_with_zero_search_replaces_fabricated_recommendation(monkeypatch):
    calls = []

    def fake_mimo(messages, tools=None):
        calls.append({"messages": list(messages), "tools": tools})
        return {"role": "assistant", "content": FABRICATED}, {"finish_reason": "stop", "usage": {}}

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", lambda query, count=5: "不应该搜索")

    # max_steps=1：第 1 步编推荐被提醒后循环结束，收尾（tools=None）仍编推荐，应被兜底替换
    answer, trace = agent.run_agent(
        [{"role": "user", "content": "国贸 50 以内 不辣"}],
        city="北京",
        area="国贸",
        max_steps=1,
    )

    assert answer == agent.UNVERIFIED_HINT
    assert len(calls) == 2
    assert calls[1]["tools"] is None
    assert calls[1]["messages"][-1]["content"] == agent.WRAPUP_PROMPT


def _multi_turn_history():
    return [
        {"role": "user", "content": "中午 50 以内，不辣，推荐 3 家。"},
        {
            "role": "assistant",
            "content": (
                "1. 老张家常菜：人均 40 元，家常菜，缺点是饭点要排队。\n"
                "2. 老王面馆：人均 45 元，面馆，缺点是座位少。\n"
                "3. 轻食工坊：人均 50 元，轻食，缺点是步行约 10 分钟。\n"
                "今天最推荐老张家常菜。"
            ),
        },
        {"role": "user", "content": "刚才的第二家，晚上营业到几点？"},
    ]


def test_followup_repeating_previous_recommendation_is_nudged(monkeypatch):
    history = _multi_turn_history()
    replies = [
        {"role": "assistant", "content": history[1]["content"]},
        {"role": "assistant", "content": "老王面馆暂未查到营业时间，建议通过地图或门店信息确认。"},
    ]
    calls = []

    def fake_mimo(messages, tools=None):
        calls.append({"messages": list(messages), "tools": tools})
        return replies[len(calls) - 1], {"finish_reason": "stop", "usage": {}}

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", lambda query, count=5: "不应该搜索")

    answer, trace = agent.run_agent(history, city="北京", area="国贸")

    assert answer == replies[1]["content"]
    assert len(calls) == 2
    assert calls[1]["messages"][-2] == {
        "role": "assistant",
        "content": agent.FOLLOWUP_TRANSITION,
    }
    assert calls[1]["messages"][-1] == {
        "role": "user",
        "content": agent.FOLLOWUP_REMINDER,
    }
    assert [e["type"] for e in trace] == ["llm", "llm"]


def test_followup_asking_to_repeat_is_not_blocked(monkeypatch):
    history = _multi_turn_history()
    history[-1] = {"role": "user", "content": "把刚才的推荐再发一遍"}
    repeated = history[1]["content"]
    calls = []

    def fake_mimo(messages, tools=None):
        calls.append(list(messages))
        return {"role": "assistant", "content": repeated}, {"finish_reason": "stop", "usage": {}}

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)

    answer, _trace = agent.run_agent(history, city="北京", area="国贸")

    assert answer == repeated
    assert len(calls) == 1


def test_followup_still_repeating_returns_fallback(monkeypatch):
    history = _multi_turn_history()
    repeated = history[1]["content"]
    calls = []

    def fake_mimo(messages, tools=None):
        calls.append(list(messages))
        return {"role": "assistant", "content": repeated}, {"finish_reason": "stop", "usage": {}}

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)

    answer, _trace = agent.run_agent(history, city="北京", area="国贸")

    assert answer == agent.FOLLOWUP_FALLBACK
    assert len(calls) == 2


def test_search_narration_triggers_tool_reminder(monkeypatch):
    calls, searched = [], []

    def fake_mimo(messages, tools=None):
        calls.append({"messages": list(messages), "tools": tools})
        if len(calls) == 1:
            return (
                {
                    "role": "assistant",
                    "content": "我需要先搜索真实信息才能推荐。让我先搜一下国贸附近人均 50 以内的餐厅。",
                },
                {"finish_reason": "stop", "usage": {}},
            )
        if len(calls) == 2:
            return _search_reply("北京 国贸 午饭"), {"finish_reason": "tool_calls", "usage": {}}
        return {"role": "assistant", "content": FABRICATED}, {"finish_reason": "stop", "usage": {}}

    def fake_search(query, count=5):
        searched.append(query)
        return "真实结果：甲店 人均 45 元"

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", fake_search)

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "国贸 50 以内 不辣"}], city="北京", area="国贸"
    )

    assert answer == FABRICATED
    assert searched == ["北京 国贸 午饭"]
    assert len(calls) == 3
    assert calls[1]["messages"][-2] == {
        "role": "assistant",
        "content": agent.SEARCH_NARRATION_TRANSITION,
    }
    assert calls[1]["messages"][-1] == {
        "role": "user",
        "content": agent.SEARCH_NARRATION_REMINDER,
    }
    assert [e["type"] for e in trace] == ["llm", "llm", "tool", "llm"]


def test_store_recommendation_then_narration_then_search(monkeypatch):
    """复现 4.4 全量 long_request 失败：编推荐被提醒后，模型只“说”要搜却不调工具。"""
    calls, searched = [], []

    def fake_mimo(messages, tools=None):
        calls.append({"messages": list(messages), "tools": tools})
        if len(calls) == 1:
            return {"role": "assistant", "content": FABRICATED}, {"finish_reason": "stop", "usage": {}}
        if len(calls) == 2:
            return (
                {"role": "assistant", "content": "让我先搜一下国贸附近人均 50 以内的餐厅。"},
                {"finish_reason": "stop", "usage": {}},
            )
        if len(calls) == 3:
            return _search_reply("北京 国贸 午饭"), {"finish_reason": "tool_calls", "usage": {}}
        return {"role": "assistant", "content": FABRICATED}, {"finish_reason": "stop", "usage": {}}

    def fake_search(query, count=5):
        searched.append(query)
        return "真实结果：甲店 人均 45 元"

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", fake_search)

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "国贸 50 以内 不辣"}], city="北京", area="国贸"
    )

    assert answer == FABRICATED
    assert searched == ["北京 国贸 午饭"]
    assert len(calls) == 4  # 编推荐→提醒；说“让我先搜”→再提醒；真正搜索；最终回答
    assert calls[2]["messages"][-1] == {
        "role": "user",
        "content": agent.SEARCH_NARRATION_REMINDER,
    }
    assert [e["type"] for e in trace] == ["llm", "llm", "llm", "tool", "llm"]

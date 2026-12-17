"""搜索硬预算：提示词管“尽量”，代码管“一定”。

每轮最多真正执行 2 个搜索，整次对话最多 4 次成功搜索；
被拦下的 tool_call 也要回填一条 tool 消息，否则下一轮模型接口会报缺 tool_call_id。
"""

import json

import agent


def _search_reply(*queries, prefix="call"):
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": f"{prefix}_{i}",
                "type": "function",
                "function": {
                    "name": "web_search",
                    "arguments": json.dumps({"query": query}, ensure_ascii=False),
                },
            }
            for i, query in enumerate(queries, start=1)
        ],
    }


def test_step_limit_blocks_extra_searches(monkeypatch):
    calls, searched = [], []
    replies = [
        (_search_reply("甲", "乙", "丙"), {"finish_reason": "tool_calls", "usage": {}}),
        ({"role": "assistant", "content": "推荐结果。"}, {"finish_reason": "stop", "usage": {}}),
    ]

    def fake_mimo(messages, tools=None):
        calls.append({"messages": list(messages), "tools": tools})
        return replies[len(calls) - 1]

    def fake_search(query, count=5):
        searched.append(query)
        return f"结果：{query}"

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", fake_search)

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "午饭"}], city="北京", area="国贸"
    )

    assert answer == "推荐结果。"
    assert searched == ["北京 国贸 甲", "北京 国贸 乙"]  # 第 3 个被拦下
    blocked = [e for e in trace if e["type"] == "tool" and not e["ok"]]
    assert len(blocked) == 1
    assert blocked[0]["error"] == "step_search_limit"
    assert "上限" in blocked[0]["result"]
    # 被拦下的 tool_call 也要有对应 tool 消息，否则下一轮接口会缺 tool_call_id
    tool_msgs = [m for m in calls[1]["messages"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["call_1", "call_2", "call_3"]


def test_total_budget_disables_tools_and_stops_searching(monkeypatch):
    calls, searched = [], []

    def fake_mimo(messages, tools=None):
        calls.append({"messages": list(messages), "tools": tools})
        if tools:
            return _search_reply(f"词{len(calls)}"), {"finish_reason": "tool_calls", "usage": {}}
        return (
            {"role": "assistant", "content": "基于已有信息回答。"},
            {"finish_reason": "stop", "usage": {}},
        )

    def fake_search(query, count=5):
        searched.append(query)
        return f"结果：{query}"

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", fake_search)

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "午饭"}],
        city="北京",
        area="国贸",
        max_steps=4,
        max_searches=2,
        max_searches_per_step=1,
    )

    assert answer == "基于已有信息回答。"
    assert len(searched) == 2
    assert len(calls) == 3
    assert calls[0]["tools"] == calls[1]["tools"] == [agent.SEARCH_TOOL]
    assert calls[2]["tools"] is None  # 预算用尽，不再给搜索工具
    assert [e["type"] for e in trace] == ["llm", "tool", "llm", "tool", "llm"]
    assert trace[-1]["step"] == 3  # 2 轮搜索后用尽预算，强制收尾是第 3 步
    wrapup = calls[2]["messages"][-1]
    assert wrapup["role"] == "user"
    assert "已经查到的信息" in wrapup["content"]


def test_total_limit_blocks_extra_call_in_same_step(monkeypatch):
    calls, searched = [], []

    def fake_mimo(messages, tools=None):
        calls.append({"messages": list(messages), "tools": tools})
        if len(calls) == 1:
            # 总预算只剩 1 次，但模型一轮发 2 个搜索词
            return _search_reply("北京 国贸 午饭", "北京 国贸 晚饭", prefix="a"), {
                "finish_reason": "tool_calls", "usage": {}
            }
        return (
            {"role": "assistant", "content": "直接回答。"},
            {"finish_reason": "stop", "usage": {}},
        )

    def fake_search(query, count=5):
        searched.append(query)
        return f"结果：{query}"

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", fake_search)

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "午饭"}],
        city="北京",
        area="国贸",
        max_searches=1,
        max_searches_per_step=2,
    )

    assert answer == "直接回答。"
    assert searched == ["北京 国贸 午饭"]  # 第 2 个因总预算用尽被拦下
    blocked = [e for e in trace if e["type"] == "tool" and not e["ok"]]
    assert len(blocked) == 1
    assert blocked[0]["error"] == "total_search_limit"
    assert blocked[0]["query"] == "北京 国贸 晚饭"
    tool_msgs = [m for m in calls[1]["messages"] if m["role"] == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["a_1", "a_2"]
    assert "上限" in tool_msgs[-1]["content"]
    assert calls[1]["tools"] is None  # 预算用尽后直接收尾，不再给工具


def test_failed_search_does_not_consume_budget(monkeypatch):
    calls, searched = [], []

    def fake_mimo(messages, tools=None):
        calls.append({"messages": list(messages), "tools": tools})
        if tools:
            return _search_reply(f"词{len(calls)}", prefix=f"r{len(calls)}"), {
                "finish_reason": "tool_calls", "usage": {}
            }
        return (
            {"role": "assistant", "content": "好了。"},
            {"finish_reason": "stop", "usage": {}},
        )

    def fake_search(query, count=5):
        searched.append(query)
        if len(searched) == 1:
            return "搜索失败：搜索接口返回 HTTP 502，请稍后再试。"
        return f"结果：{query}"

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", fake_search)

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "午饭"}],
        city="北京",
        area="国贸",
        max_searches=1,
        max_searches_per_step=1,
    )

    assert answer == "好了。"
    assert len(searched) == 2  # 第一次接口失败不占预算，第二次仍允许搜
    assert calls[0]["tools"] == calls[1]["tools"] == [agent.SEARCH_TOOL]
    assert calls[2]["tools"] is None  # 第二次成功后才用尽预算
    assert any(
        "搜索失败" in e.get("result", "") for e in trace if e["type"] == "tool"
    )


def test_default_budget_stops_after_four_successful_searches(monkeypatch):
    calls, searched = [], []

    def fake_mimo(messages, tools=None):
        calls.append({"messages": list(messages), "tools": tools})
        if tools:
            return _search_reply(f"词{len(calls)}", prefix=f"d{len(calls)}"), {
                "finish_reason": "tool_calls", "usage": {}
            }
        return (
            {"role": "assistant", "content": "够了。"},
            {"finish_reason": "stop", "usage": {}},
        )

    def fake_search(query, count=5):
        searched.append(query)
        return f"结果：{query}"

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", fake_search)

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "午饭"}],
        city="北京",
        area="国贸",
        max_steps=6,
    )

    assert answer == "够了。"
    assert len(searched) == 4
    assert len(calls) == 5
    assert all(c["tools"] == [agent.SEARCH_TOOL] for c in calls[:4])
    assert calls[4]["tools"] is None
    assert agent.MAX_SEARCHES == 4
    assert agent.MAX_SEARCHES_PER_STEP == 2


def test_wrapup_pseudo_tool_call_text_is_replaced_with_fallback(monkeypatch):
    fake_text = (
        "<tool_call><function=web_search>"
        "<parameter=query>北京 国贸 午饭</parameter></function></tool_call>"
    )
    calls = []

    def fake_mimo(messages, tools=None):
        calls.append({"messages": list(messages), "tools": tools})
        if tools:
            return _search_reply("北京 国贸 午饭"), {"finish_reason": "tool_calls", "usage": {}}
        return (
            {"role": "assistant", "content": fake_text},
            {"finish_reason": "stop", "usage": {}},
        )

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", lambda query, count=5: "结果：A 店")

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "午饭"}],
        city="北京",
        area="国贸",
        max_searches=1,
        max_searches_per_step=1,
    )

    assert "<tool_call>" not in answer
    assert "信息还是不够" in answer
    assert len(calls) == 2
    assert calls[-1]["tools"] is None


def test_main_loop_pseudo_tool_call_text_is_replaced_with_fallback(monkeypatch):
    fake_text = (
        "<tool_call><function=web_search>"
        "<parameter=query>午饭</parameter></function></tool_call>"
    )

    def fake_mimo(messages, tools=None):
        return (
            {"role": "assistant", "content": fake_text},
            {"finish_reason": "stop", "usage": {}},
        )

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", lambda query, count=5: "不应该走到这里")

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "午饭"}], city="北京", area="国贸"
    )

    assert "<tool_call>" not in answer
    assert "补充一下预算或口味" in answer
    assert [e["type"] for e in trace] == ["llm"]

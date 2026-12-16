"""离线测试：不联网、不花钱，先锁住 Agent 的主链路。"""

import agent
import pytest


def test_search_then_answer(monkeypatch):
    calls = []
    replies = [
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "call_1", "type": "function",
            "function": {"name": "web_search", "arguments": '{"query": "国贸 不辣 午饭"}'},
        }]},
        {"role": "assistant", "content": "推荐 A 店，人均 45 元。"},
    ]
    searched = []

    def fake_mimo(messages, tools=None):
        calls.append({"messages": list(messages), "tools": tools})
        return replies[len(calls) - 1], {}

    def fake_search(query, count=5):
        searched.append(query)
        return "模拟搜索结果：A 店，人均 45 元"

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)      # 必须 patch agent 里的名字
    monkeypatch.setattr(agent, "web_search", fake_search)

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "50 以内，不吃辣"}], city="北京", area="国贸"
    )

    assert answer == "推荐 A 店，人均 45 元。"
    assert searched == ["北京 国贸 不辣 午饭"]                # 自动补了城市，只搜一次
    assert [event["type"] for event in trace] == ["llm", "tool", "llm"]
    search_event = trace[1]
    assert search_event["query"] == "北京 国贸 不辣 午饭"
    assert search_event["result"] == "模拟搜索结果：A 店，人均 45 元"
    assert search_event["ok"] is True


    # 模型调用两次，都带工具；第二次的末尾是 id 对得上的 tool 消息
    assert len(calls) == 2
    assert calls[0]["tools"] == calls[1]["tools"] == [agent.SEARCH_TOOL]
    tool_msg = calls[1]["messages"][-1]
    assert tool_msg["role"] == "tool"
    assert tool_msg["tool_call_id"] == "call_1"
    assert "模拟搜索结果" in tool_msg["content"]

    # 系统提示词带上了位置
    system_msg = calls[0]["messages"][0]
    assert system_msg["role"] == "system"
    assert "北京" in system_msg["content"] and "国贸" in system_msg["content"]

@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        ("web_search", "{不是JSON", "不是合法 JSON"),
        ("delete_file", '{"query": "国贸"}', "未知工具：delete_file"),
        ("web_search", '{"query": "   "}', "搜索词为空"),
    ],
)
def test_bad_tool_calls_are_fed_back(monkeypatch, name, arguments, expected):
    replies = [
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": "call_1", "type": "function",
            "function": {"name": name, "arguments": arguments},
        }]},
        {"role": "assistant", "content": "查不到就直说。"},
    ]
    calls, searched = [], []

    def fake_mimo(messages, tools=None):
        calls.append(list(messages))
        return replies[len(calls) - 1], {}

    def fake_search(query, count=5):
        searched.append(query)
        return "不应该走到这里"

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", fake_search)

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "午饭吃什么"}], city="北京", area="国贸"
    )

    assert answer == "查不到就直说。"
    assert searched == []          # 坏调用不能真的去搜索
    assert [e for e in trace if e["type"] == "tool" and e["ok"]] == []
    assert trace[1]["ok"] is False  # 坏调用本身记在 trace 里，方便复盘
    tool_msg = calls[1][-1]        # 模型第二次被调用时，最后一条是回填的 tool 消息
    assert tool_msg["role"] == "tool"
    assert tool_msg["tool_call_id"] == "call_1"
    assert expected in tool_msg["content"]
def test_duplicate_query_is_not_searched_twice(monkeypatch):
    def ask_search(call_id):
        return {"role": "assistant", "content": None, "tool_calls": [{
            "id": call_id, "type": "function",
            "function": {"name": "web_search", "arguments": '{"query": "北京 国贸 午饭"}'},
        }]}

    replies = [
        ask_search("call_1"),
        ask_search("call_2"),
        {"role": "assistant", "content": "就这些。"},
    ]
    calls, searched = [], []

    def fake_mimo(messages, tools=None):
        calls.append(list(messages))
        return replies[len(calls) - 1], {}

    def fake_search(query, count=5):
        searched.append(query)
        return "已有结果"

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", fake_search)

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "国贸午饭"}], city="北京", area="国贸"
    )

    assert answer == "就这些。"
    assert searched == ["北京 国贸 午饭"]     # 只真正搜了一次
    assert len([e for e in trace if e["type"] == "tool" and e["ok"]]) == 1
    assert any(e.get("error") == "duplicate_query" for e in trace)
    repeat_msg = calls[2][-1]                  # 第三次调模型前，最后一条是第二次的 tool 结果
    assert repeat_msg["role"] == "tool"
    assert repeat_msg["tool_call_id"] == "call_2"
    assert "已经搜过" in repeat_msg["content"]


def test_max_steps_forces_final_answer_without_tools(monkeypatch):
    def ask_search(i):
        return {"role": "assistant", "content": None, "tool_calls": [{
            "id": f"call_{i}", "type": "function",
            "function": {"name": "web_search", "arguments": f'{{"query": "北京 国贸 午饭 {i}"}}'},
        }]}

    calls = []

    def fake_mimo(messages, tools=None):
        calls.append({"messages": list(messages), "tools": tools})
        if len(calls) <= 2:
            return ask_search(len(calls)),{}
        return {"role": "assistant", "content": "基于已有信息，推荐 A 店。"},{}

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", lambda query, count=5: f"结果：{query}")

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "午饭"}], city="北京", area="国贸", max_steps=2
    )

    assert answer == "基于已有信息，推荐 A 店。"
    assert len(calls) == 3                  # 2 轮搜索 + 1 次强制收尾
    assert [e["type"] for e in trace] == ["llm", "tool", "llm", "tool", "llm"]
    assert len([e for e in trace if e["type"] == "tool" and e["ok"]]) == 2
    assert calls[2]["tools"] is None        # 收尾那次不给工具
    assert calls[2]["messages"][-1]["role"] == "user"
    assert "已经查到的信息" in calls[2]["messages"][-1]["content"]


def test_wrapup_failure_raises_agent_error_with_trace(monkeypatch):
    def fake_mimo(messages, tools=None):
        if tools:                           # 搜索阶段：一直要求搜索
            return {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "web_search", "arguments": '{"query": "北京 国贸 午饭"}'},
            }]},{}
        raise RuntimeError("模拟收尾调用失败：secret-detail")   # 收尾那次（tools=None）直接失败

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", lambda query, count=5: "结果")

    with pytest.raises(agent.AgentError) as exc_info:
        agent.run_agent(
            [{"role": "user", "content": "午饭"}], city="北京", area="国贸", max_steps=1
        )

    exc = exc_info.value
    assert exc.user_message == agent.FAILURE_HINT
    assert "信息还是不够" not in exc.user_message
    assert "secret-detail" not in exc.user_message
    assert len([e for e in exc.trace if e["type"] == "tool" and e["ok"]]) == 1
    assert exc.trace[-1]["type"] == "llm" and exc.trace[-1]["ok"] is False
    assert exc.trace[-1]["error"] == "RuntimeError"



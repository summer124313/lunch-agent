"""结构化 trace：每一步（调模型 / 调工具）都留下耗时、结果和错误，能复盘、能导出 JSON。"""

import json
import pytest
import agent


def _fake_clock(monkeypatch):
    """假时钟：每调用一次走 1 秒，这样每步耗时都是确定的 1000 ms。"""
    ticks = iter(range(100))
    monkeypatch.setattr(agent, "_clock", lambda: float(next(ticks)))


def test_trace_records_each_step(monkeypatch):
    _fake_clock(monkeypatch)
    replies = [
        (
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "web_search", "arguments": '{"query": "国贸 午饭"}'},
            }]},
            {"finish_reason": "tool_calls",
             "usage": {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}},
        ),
        (
            {"role": "assistant", "content": "推荐 A 店。"},
            {"finish_reason": "stop",
             "usage": {"prompt_tokens": 180, "completion_tokens": 30, "total_tokens": 210}},
        ),
    ]
    calls = []

    def fake_mimo(messages, tools=None):
        calls.append(tools)
        return replies[len(calls) - 1]

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", lambda query, count=5: "A 店，人均 45")

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "午饭"}], city="北京", area="国贸"
    )

    assert answer == "推荐 A 店。"
    assert [event["type"] for event in trace] == ["llm", "tool", "llm"]
    assert [event["step"] for event in trace] == [1, 1, 2]
    assert [event["duration_ms"] for event in trace] == [1000, 1000, 1000]

    llm1, tool1, llm2 = trace
    assert llm1["ok"] is True
    assert llm1["finish_reason"] == "tool_calls"
    assert llm1["usage"]["total_tokens"] == 120
    assert tool1 == {
        "type": "tool", "step": 1, "name": "web_search", "query": "北京 国贸 午饭",
        "result": "A 店，人均 45", "duration_ms": 1000, "ok": True,
    }
    assert llm2["ok"] is True
    assert llm2["finish_reason"] == "stop"
    assert llm2["usage"]["total_tokens"] == 210

    assert agent.summarize_trace(trace) == {
        "duration_ms": 3000,
        "llm_calls": 2,
        "searches": 1,
        "mcp_calls": 0,
        "errors": 0,
        "prompt_tokens": 280,
        "completion_tokens": 50,
        "total_tokens": 330,
    }
    json.dumps(trace, ensure_ascii=False)  # trace 必须能直接导出成 JSON


def test_trace_records_failed_tool_call(monkeypatch):
    _fake_clock(monkeypatch)
    replies = [
        (
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "delete_file", "arguments": '{"path": "x"}'},
            }]},
            {"finish_reason": "tool_calls", "usage": {}},
        ),
        ({"role": "assistant", "content": "我只能帮你搜午饭。"},
         {"finish_reason": "stop", "usage": {}}),
    ]
    calls = []
    searched = []

    def fake_mimo(messages, tools=None):
        calls.append(tools)
        return replies[len(calls) - 1]

    def fake_search(query, count=5):
        searched.append(query)
        return "不应该走到这里"

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", fake_search)

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "午饭"}], city="北京", area="国贸"
    )

    assert answer == "我只能帮你搜午饭。"
    assert searched == []
    tool_event = next(event for event in trace if event["type"] == "tool")
    assert tool_event["ok"] is False
    assert tool_event["error"] == "unknown_tool"
    assert tool_event["name"] == "delete_file"
    assert "未知工具" in tool_event["result"]
    assert agent.summarize_trace(trace)["errors"] == 1
    assert agent.summarize_trace(trace)["searches"] == 0


def test_trace_records_wrapup_failure_without_raw_message(monkeypatch):
    def fake_mimo(messages, tools=None):
        if tools:
            return {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "web_search", "arguments": '{"query": "北京 国贸 午饭"}'},
            }]}, {}
        raise RuntimeError("上游返回了一大段原始错误：secret-detail")

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", lambda query, count=5: "结果")

    with pytest.raises(agent.AgentError) as exc_info:
        agent.run_agent(
            [{"role": "user", "content": "午饭"}], city="北京", area="国贸", max_steps=1
        )

    exc = exc_info.value
    assert "信息还是不够" not in exc.user_message
    assert "secret-detail" not in exc.user_message
    trace = exc.trace
    assert [event["type"] for event in trace] == ["llm", "tool", "llm"]
    assert trace[-1]["ok"] is False
    assert trace[-1]["error"] == "RuntimeError"
    assert trace[-1]["step"] == 2
    assert "secret-detail" not in json.dumps(trace, ensure_ascii=False)


def test_trace_records_truncated_llm_call(monkeypatch):
    def fake_mimo(messages, tools=None):
        raise agent.TruncatedResponse(agent.TRUNCATED_HINT)

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "午饭"}], city="北京", area="国贸"
    )

    assert "截断" in answer
    assert len(trace) == 1
    assert trace[0]["type"] == "llm"
    assert trace[0]["ok"] is False
    assert trace[0]["error"] == "TruncatedResponse"
    assert trace[0]["step"] == 1


def test_summarize_trace_handles_empty_and_missing_usage():
    assert agent.summarize_trace([]) == {
        "duration_ms": 0, "llm_calls": 0, "searches": 0, "mcp_calls": 0, "errors": 0,
        "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
    }
    trace = [{
        "type": "llm", "step": 1, "duration_ms": 5, "ok": True,
        "finish_reason": "stop", "usage": {},
    }]
    assert agent.summarize_trace(trace)["total_tokens"] == 0

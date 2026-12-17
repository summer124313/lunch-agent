"""失败处理：失败要明确报出来，上游原文不上页面，只把标准字段回填进历史。"""

import json
import time

import agent
import pytest
import tools


class FakeResponse:
    def __init__(self, status_code, text=""):
        self.status_code = status_code
        self.text = text

    def json(self):
        return {}


def test_search_round_failure_raises_agent_error_with_trace(monkeypatch):
    def fake_mimo(messages, tools=None):
        raise RuntimeError("MiMo 返回 HTTP 401：<html>secret-body</html>")

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)

    with pytest.raises(agent.AgentError) as exc_info:
        agent.run_agent(
            [{"role": "user", "content": "午饭"}], city="北京", area="国贸"
        )

    exc = exc_info.value
    assert exc.user_message == agent.FAILURE_HINT
    assert "secret-body" not in exc.user_message
    assert "HTTP 401" not in exc.user_message
    assert len(exc.trace) == 1
    assert exc.trace[0]["type"] == "llm"
    assert exc.trace[0]["ok"] is False
    assert exc.trace[0]["error"] == "RuntimeError"
    assert exc.trace[0]["step"] == 1
    assert "secret-body" not in json.dumps(exc.trace, ensure_ascii=False)


def test_non_standard_fields_are_not_fed_back(monkeypatch):
    calls = []
    replies = [
        (
            {"role": "assistant", "content": None, "reasoning_content": "内部推理过程",
             "extra_note": "不该回传", "tool_calls": [{
                 "id": "call_1", "type": "function", "index": 0,
                 "function": {"name": "web_search", "arguments": '{"query": "国贸 午饭"}'},
             }]},
            {"finish_reason": "tool_calls", "usage": {}},
        ),
        ({"role": "assistant", "content": "推荐 A 店。", "reasoning_content": "又一段推理"},
         {"finish_reason": "stop", "usage": {}}),
    ]

    def fake_mimo(messages, tools=None):
        calls.append(json.loads(json.dumps(messages, ensure_ascii=False)))  # 快照当时的历史
        return replies[len(calls) - 1]

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", lambda query, count=5: "A 店")

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "午饭"}], city="北京", area="国贸"
    )

    assert answer == "推荐 A 店。"
    assistant_msg = next(m for m in calls[1] if m["role"] == "assistant")
    assert assistant_msg == {
        "role": "assistant",
        "content": None,
        "tool_calls": [{
            "id": "call_1", "type": "function",
            "function": {"name": "web_search", "arguments": '{"query": "国贸 午饭"}'},
        }],
    }
    assert "内部推理过程" not in json.dumps(calls[1], ensure_ascii=False)
    assert "extra_note" not in json.dumps(calls[1], ensure_ascii=False)


def test_missing_tool_call_id_still_matches_after_cleaning(monkeypatch):
    calls = []
    replies = [
        (
            {"role": "assistant", "content": None, "reasoning_content": "思考",
             "tool_calls": [{
                 "type": "function",
                 "function": {"name": "web_search", "arguments": '{"query": "国贸 午饭"}'},
             }]},
            {"finish_reason": "tool_calls", "usage": {}},
        ),
        ({"role": "assistant", "content": "推荐 A 店。"}, {"finish_reason": "stop", "usage": {}}),
    ]

    def fake_mimo(messages, tools=None):
        calls.append(json.loads(json.dumps(messages, ensure_ascii=False)))
        return replies[len(calls) - 1]

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", lambda query, count=5: "A 店")

    agent.run_agent([{"role": "user", "content": "午饭"}], city="北京", area="国贸")

    history = calls[1]
    assistant_msg = next(m for m in history if m["role"] == "assistant")
    tool_msg = next(m for m in history if m["role"] == "tool")
    assert assistant_msg["tool_calls"][0]["id"]
    assert tool_msg["tool_call_id"] == assistant_msg["tool_calls"][0]["id"]


def test_tool_failure_message_does_not_leak_raw_response(monkeypatch):
    monkeypatch.setattr(tools, "DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setattr(
        tools.requests, "post",
        lambda *args, **kwargs: FakeResponse(502, "<html>bad gateway secret-body</html>"),
    )
    sleeps = []
    monkeypatch.setattr(time, "sleep", sleeps.append)

    result = tools.web_search("北京国贸 午饭", count=3)

    assert result.startswith("搜索失败：")
    assert "HTTP 502" in result
    assert "secret-body" not in result
    assert "<html>" not in result
    assert len(sleeps) == tools.SEARCH_MAX_ATTEMPTS - 1  # 502 是临时故障，重试过

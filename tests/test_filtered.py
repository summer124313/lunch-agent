"""安全过滤测试：上游 content_filter 时不能把英文拒绝原文当回答。"""

import agent
import pytest


class FakeResponse:
    def __init__(self, data):
        self.status_code = 200
        self.text = ""
        self._data = data

    def json(self):
        return self._data


def test_call_mimo_raises_on_content_filter(monkeypatch):
    monkeypatch.setattr(agent, "MIMO_API_KEY", "test-key")
    data = {"choices": [{
        "message": {
            "role": "assistant",
            "content": "The request was rejected because it was considered high risk",
        },
        "finish_reason": "content_filter",
    }]}
    monkeypatch.setattr(agent.requests, "post", lambda *args, **kwargs: FakeResponse(data))

    with pytest.raises(agent.ResponseBlocked) as exc_info:
        agent.call_mimo([{"role": "user", "content": "午饭"}])

    message = str(exc_info.value)
    assert message == agent.FILTERED_HINT
    assert "high risk" not in message


def test_call_mimo_rejects_unknown_finish_reason(monkeypatch):
    monkeypatch.setattr(agent, "MIMO_API_KEY", "test-key")
    data = {"choices": [{
        "message": {"role": "assistant", "content": "推荐 A 店"},
        "finish_reason": "unexpected_reason",
    }]}
    monkeypatch.setattr(agent.requests, "post", lambda *args, **kwargs: FakeResponse(data))

    with pytest.raises(RuntimeError, match="结束原因") as exc_info:
        agent.call_mimo([{"role": "user", "content": "午饭"}])

    assert not isinstance(exc_info.value, agent.ResponseBlocked)


def test_run_agent_content_filter_returns_friendly_hint_and_trace(monkeypatch):
    def fake_mimo(messages, tools=None):
        raise agent.ResponseBlocked(agent.FILTERED_HINT)

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "午饭"}], city="北京", area="国贸"
    )

    assert answer == agent.FILTERED_HINT
    assert "high risk" not in answer
    assert [e for e in trace if e["type"] == "tool"] == []
    assert trace[-1]["type"] == "llm" and trace[-1]["ok"] is False
    assert trace[-1]["error"] == "ResponseBlocked"


def test_wrapup_content_filter_is_not_disguised_as_missing_info(monkeypatch):
    def fake_mimo(messages, tools=None):
        if tools:
            return {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "web_search", "arguments": '{"query": "北京 国贸 午饭"}'},
            }]}, {}
        raise agent.ResponseBlocked(agent.FILTERED_HINT)

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", lambda query, count=5: "结果")

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "午饭"}], city="北京", area="国贸", max_steps=1
    )

    assert answer == agent.FILTERED_HINT
    assert "信息还是不够" not in answer
    assert len([e for e in trace if e["type"] == "tool" and e["ok"]]) == 1
    assert trace[-1]["type"] == "llm" and trace[-1]["ok"] is False
    assert trace[-1]["error"] == "ResponseBlocked"

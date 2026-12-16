"""截断测试：模型回复写一半时，不能静默当成完整回答。"""

import agent
import pytest


class FakeResponse:
    def __init__(self, data):
        self.status_code = 200
        self.text = ""
        self._data = data

    def json(self):
        return self._data


def test_call_mimo_raises_on_truncated_reply(monkeypatch):
    monkeypatch.setattr(agent, "MIMO_API_KEY", "test-key")
    data = {"choices": [{
        "message": {"role": "assistant", "content": "推荐 A 店，人均 45"},
        "finish_reason": "length",
    }]}
    monkeypatch.setattr(agent.requests, "post", lambda *args, **kwargs: FakeResponse(data))

    with pytest.raises(agent.TruncatedResponse) as exc_info:
        agent.call_mimo([{"role": "user", "content": "午饭"}])

    assert "截断" in str(exc_info.value)


def test_call_mimo_accepts_normal_reply_with_bigger_budget(monkeypatch):
    monkeypatch.setattr(agent, "MIMO_API_KEY", "test-key")
    sent = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        sent.update(json)
        return FakeResponse({"choices": [{
            "message": {"role": "assistant", "content": "推荐 A 店"},
            "finish_reason": "stop",
        }]})

    monkeypatch.setattr(agent.requests, "post", fake_post)

    message , meta = agent.call_mimo(
        [{"role": "user", "content": "午饭"}], tools=[agent.SEARCH_TOOL]
    )

    assert message == {"role": "assistant", "content": "推荐 A 店"}
    assert sent["max_completion_tokens"] >= 2048
    assert sent["tools"] == [agent.SEARCH_TOOL]


def test_run_agent_does_not_return_truncated_answer_as_final(monkeypatch):
    def fake_mimo(messages, tools=None):
        raise agent.TruncatedResponse(agent.TRUNCATED_HINT)

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "午饭"}], city="北京", area="国贸"
    )

    assert "截断" in answer
    assert [e for e in trace if e["type"] == "tool"] == []
    assert trace[-1]["type"] == "llm" and trace[-1]["ok"] is False
    assert trace[-1]["error"] == "TruncatedResponse"


def test_wrapup_truncation_is_not_disguised_as_missing_info(monkeypatch):
    def fake_mimo(messages, tools=None):
        if tools:
            return {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_1", "type": "function",
                "function": {"name": "web_search", "arguments": '{"query": "北京 国贸 午饭"}'},
            }]},{}
        raise agent.TruncatedResponse(agent.TRUNCATED_HINT)

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", lambda query, count=5: "结果")

    answer, trace = agent.run_agent(
        [{"role": "user", "content": "午饭"}], city="北京", area="国贸", max_steps=1
    )

    assert "截断" in answer
    assert "信息还是不够" not in answer
    assert len([e for e in trace if e["type"] == "tool" and e["ok"]]) == 1
    assert trace[-1]["type"] == "llm" and trace[-1]["ok"] is False
    assert trace[-1]["error"] == "TruncatedResponse"
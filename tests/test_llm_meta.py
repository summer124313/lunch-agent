"""模型回执（meta）：call_mimo 除了 message，还要交出 finish_reason 和 token 用量。"""

import agent


class FakeResponse:
    def __init__(self, data):
        self.status_code = 200
        self.text = ""
        self._data = data

    def json(self):
        return self._data


def _fake_post(monkeypatch, data):
    monkeypatch.setattr(agent, "MIMO_API_KEY", "test-key")
    monkeypatch.setattr(agent.requests, "post", lambda *args, **kwargs: FakeResponse(data))


def test_call_mimo_returns_finish_reason_and_usage(monkeypatch):
    _fake_post(monkeypatch, {
        "choices": [{
            "message": {"role": "assistant", "content": "推荐 A 店"},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150},
    })

    message, meta = agent.call_mimo([{"role": "user", "content": "午饭"}])

    assert message == {"role": "assistant", "content": "推荐 A 店"}
    assert meta["finish_reason"] == "stop"
    assert meta["usage"] == {"prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150}


def test_call_mimo_tolerates_missing_usage(monkeypatch):
    _fake_post(monkeypatch, {"choices": [{
        "message": {"role": "assistant", "content": "推荐 A 店"},
        "finish_reason": "stop",
    }]})

    message, meta = agent.call_mimo([{"role": "user", "content": "午饭"}])

    assert message["content"] == "推荐 A 店"
    assert meta["finish_reason"] == "stop"
    assert meta["usage"] == {}

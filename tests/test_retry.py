"""重试测试：429/5xx/网络抖动自动退避重试；400/401 立刻失败；截断不重试。"""

import time

import agent
import pytest
import requests


class FakeResponse:
    def __init__(self, status_code, text="", finish_reason="stop"):
        self.status_code = status_code
        self.text = text
        self._data = {"choices": [{
            "message": {"role": "assistant", "content": "推荐 A 店"},
            "finish_reason": finish_reason,
        }]}

    def json(self):
        return self._data


def _setup(monkeypatch, outcomes):
    """每次请求依次返回 outcomes 里的 FakeResponse 或抛出异常。"""
    monkeypatch.setattr(agent, "MIMO_API_KEY", "test-key")
    calls, sleeps = [], []

    def fake_post(*args, **kwargs):
        outcome = outcomes[len(calls)]
        calls.append(kwargs["json"])
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(agent.requests, "post", fake_post)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    return calls, sleeps


def test_transient_errors_are_retried_with_backoff(monkeypatch):
    calls, sleeps = _setup(monkeypatch, [
        FakeResponse(429, text="too many requests"),
        FakeResponse(500, text="boom"),
        FakeResponse(200),
    ])

    message, meta  = agent.call_mimo([{"role": "user", "content": "午饭"}])

    assert message["content"] == "推荐 A 店"
    assert len(calls) == 3
    assert sleeps == [agent.BACKOFF_SECONDS, agent.BACKOFF_SECONDS * 2]


def test_network_error_is_retried(monkeypatch):
    calls, sleeps = _setup(monkeypatch, [
        requests.ConnectionError("网络断了"),
        requests.Timeout("超时"),
        FakeResponse(200),
    ])

    message, meta = agent.call_mimo([{"role": "user", "content": "午饭"}])

    assert message["content"] == "推荐 A 店"
    assert len(calls) == 3
    assert len(sleeps) == 2


def test_retry_stops_after_max_attempts(monkeypatch):
    calls, sleeps = _setup(monkeypatch, [FakeResponse(503, text="unavailable")] * 5)

    with pytest.raises(RuntimeError) as exc_info:
        agent.call_mimo([{"role": "user", "content": "午饭"}])

    assert "HTTP 503" in str(exc_info.value)
    assert len(calls) == agent.MAX_ATTEMPTS
    assert len(sleeps) == agent.MAX_ATTEMPTS - 1


@pytest.mark.parametrize("status", [400, 401])
def test_client_errors_fail_fast_without_retry(monkeypatch, status):
    calls, sleeps = _setup(monkeypatch, [FakeResponse(status, text="bad request")])

    with pytest.raises(RuntimeError) as exc_info:
        agent.call_mimo([{"role": "user", "content": "午饭"}])

    assert f"HTTP {status}" in str(exc_info.value)
    assert len(calls) == 1
    assert sleeps == []


def test_truncated_reply_is_not_retried(monkeypatch):
    calls, sleeps = _setup(monkeypatch, [FakeResponse(200, finish_reason="length")])

    with pytest.raises(agent.TruncatedResponse):
        agent.call_mimo([{"role": "user", "content": "午饭"}])

    assert len(calls) == 1
    assert sleeps == []

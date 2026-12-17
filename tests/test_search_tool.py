"""搜索工具健壮性：临时故障退避重试；401/402/403 快速失败并标记“搜索服务不可用”。"""

import json
import time

import agent
import pytest
import requests
import tools


class FakeResponse:
    def __init__(self, status_code, data=None, text=""):
        self.status_code = status_code
        self._data = data
        self.text = text

    def json(self):
        if self._data is None:
            raise ValueError("not json")
        return self._data


OK_DATA = {
    "results": [
        {
            "title": "A 店",
            "summary": "人均 45 元，不辣家常菜",
            "url": "https://example.com/a",
            "site_name": "示例",
            "date": "2026-12-17",
        }
    ]
}


def _setup(monkeypatch, outcomes):
    """每次请求依次返回 outcomes 里的 FakeResponse 或抛出异常；记录调用与休眠。"""
    monkeypatch.setattr(tools, "DEEPSEEK_API_KEY", "test-key")
    calls, sleeps = [], []

    def fake_post(*args, **kwargs):
        outcome = outcomes[len(calls)]
        calls.append(kwargs.get("json"))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(tools.requests, "post", fake_post)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    return calls, sleeps


def test_transient_search_errors_are_retried_with_backoff(monkeypatch):
    calls, sleeps = _setup(
        monkeypatch,
        [
            FakeResponse(429, text="too many requests"),
            FakeResponse(500, text="boom"),
            FakeResponse(200, data=OK_DATA),
        ],
    )

    result = tools.web_search("北京国贸 午饭", count=3)

    assert "A 店" in result
    assert "人均 45 元" in result
    assert len(calls) == 3
    assert sleeps == [tools.SEARCH_BACKOFF_SECONDS, tools.SEARCH_BACKOFF_SECONDS * 2]


def test_search_network_error_is_retried(monkeypatch):
    calls, sleeps = _setup(
        monkeypatch,
        [
            requests.ConnectionError("网络断了"),
            requests.Timeout("超时"),
            FakeResponse(200, data=OK_DATA),
        ],
    )

    result = tools.web_search("北京国贸 午饭", count=3)

    assert "A 店" in result
    assert len(calls) == 3
    assert len(sleeps) == 2


def test_search_retry_exhausted_returns_failure(monkeypatch):
    calls, sleeps = _setup(
        monkeypatch,
        [FakeResponse(503, text="unavailable")] * 5,
    )

    result = tools.web_search("北京国贸 午饭", count=3)

    assert result.startswith(tools.SEARCH_FAILURE_PREFIX)
    assert "HTTP 503" in result
    assert len(calls) == tools.SEARCH_MAX_ATTEMPTS
    assert len(sleeps) == tools.SEARCH_MAX_ATTEMPTS - 1


@pytest.mark.parametrize(
    "status,hint",
    [(401, "API key"), (402, "余额不足"), (403, "无权限")],
)
def test_fatal_search_status_fails_fast(monkeypatch, status, hint):
    calls, sleeps = _setup(monkeypatch, [FakeResponse(status, text="raw-body")])

    result = tools.web_search("北京国贸 午饭", count=3)

    assert result.startswith(tools.SEARCH_UNAVAILABLE_PREFIX)
    assert f"HTTP {status}" in result
    assert hint in result
    assert "raw-body" not in result
    assert len(calls) == 1  # 不重试
    assert sleeps == []


def test_other_client_error_is_not_retried(monkeypatch):
    calls, sleeps = _setup(monkeypatch, [FakeResponse(400, text="bad request")])

    result = tools.web_search("北京国贸 午饭", count=3)

    assert result.startswith(tools.SEARCH_FAILURE_PREFIX)
    assert "HTTP 400" in result
    assert len(calls) == 1
    assert sleeps == []


def _search_reply(query="北京 国贸 午饭"):
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "web_search",
                    "arguments": json.dumps({"query": query}, ensure_ascii=False),
                },
            }
        ],
    }


def test_fatal_search_aborts_agent_run_with_friendly_error(monkeypatch):
    calls, searched = [], []

    def fake_mimo(messages, tools=None):
        calls.append({"messages": list(messages), "tools": tools})
        return _search_reply(), {"finish_reason": "tool_calls", "usage": {}}

    def fake_search(query, count=5):
        searched.append(query)
        return "搜索服务不可用：搜索接口返回 HTTP 402（账户余额不足），暂时无法查询真实店铺信息。"

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", fake_search)

    with pytest.raises(agent.SearchUnavailableError) as exc_info:
        agent.run_agent(
            [{"role": "user", "content": "午饭"}], city="北京", area="国贸"
        )

    exc = exc_info.value
    assert isinstance(exc, agent.AgentError)
    assert exc.user_message == agent.SEARCH_UNAVAILABLE_HINT
    assert "HTTP" not in exc.user_message
    assert "402" not in exc.user_message
    assert len(calls) == 1  # 不再多调一轮模型
    assert len(searched) == 1
    assert [event["type"] for event in exc.trace] == ["llm", "tool"]
    tool_event = exc.trace[-1]
    assert tool_event["ok"] is False
    assert tool_event["error"] == "search_unavailable"
    assert "搜索服务不可用" in tool_event["result"]

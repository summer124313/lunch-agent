"""答案真实性：回答里没有来源的电话号码会被替换，来源里有的电话保留。"""

import json

import agent


def _ok(content):
    return {"role": "assistant", "content": content}, {"finish_reason": "stop", "usage": {}}


def _search_call(query="北京 国贸 午饭"):
    return (
        {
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
        },
        {"finish_reason": "tool_calls", "usage": {}},
    )


def test_fabricated_phone_is_replaced(monkeypatch):
    calls = []
    reply = "老王面馆的营业时间暂无数据，建议电话确认：010-65888888。"

    def fake_mimo(messages, tools=None):
        calls.append(list(messages))
        return _ok(reply)

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)

    history = [
        {"role": "user", "content": "推荐 3 家。"},
        {"role": "assistant", "content": "1. 老张家常菜 2. 老王面馆 3. 轻食工坊"},
        {"role": "user", "content": "第二家营业到几点？"},
    ]
    answer, _trace = agent.run_agent(history, city="北京", area="国贸")

    assert "010-65888888" not in answer
    assert agent.UNVERIFIED_PHONE_HINT in answer
    assert "暂无数据" in answer


def test_phone_from_search_result_is_kept(monkeypatch):
    replies = [
        _search_call(),
        _ok("老王面馆营业到 22 点，电话 010-65888888，建议出发前确认。"),
    ]
    calls = []

    def fake_mimo(messages, tools=None):
        calls.append(list(messages))
        return replies[len(calls) - 1]

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(
        agent,
        "web_search",
        lambda query, count=5: "老王面馆 营业时间 10:00-22:00 电话：010-65888888",
    )

    answer, _trace = agent.run_agent(
        [{"role": "user", "content": "国贸 50 以内"}], city="北京", area="国贸"
    )

    assert "010-65888888" in answer
    assert agent.UNVERIFIED_PHONE_HINT not in answer


def test_phone_from_history_is_kept(monkeypatch):
    history = [
        {"role": "user", "content": "推荐 3 家。"},
        {"role": "assistant", "content": "老王面馆，电话 010-65888888。"},
        {"role": "user", "content": "第二家电话多少？"},
    ]
    monkeypatch.setattr(
        agent,
        "call_mimo",
        lambda messages, tools=None: _ok("老王面馆电话是 010-65888888，建议出发前确认。"),
    )

    answer, _trace = agent.run_agent(history, city="北京", area="国贸")

    assert "010-65888888" in answer
    assert agent.UNVERIFIED_PHONE_HINT not in answer


def test_sanitizer_matches_number_formats_and_normalizes_digits():
    sources = [{"role": "tool", "content": "门店电话：010 65888888，手机 138-0013-8000"}]
    text = "座机 010-65888888，手机 13800138000，400 电话 400-123-4567。"
    cleaned = agent._sanitize_unverified_phones(text, sources)

    assert "010-65888888" in cleaned       # 来源里出现过（分隔符不同也算）
    assert "13800138000" in cleaned        # 来源里出现过（连字符不同也算）
    assert "400-123-4567" not in cleaned   # 来源里没有 → 替换
    assert cleaned.count(agent.UNVERIFIED_PHONE_HINT) == 1


def test_wrapup_answer_also_sanitizes_phone(monkeypatch):
    replies = [
        _search_call(),
        _ok("推荐老王面馆，电话 010-65888888，建议确认。"),
    ]
    calls = []

    def fake_mimo(messages, tools=None):
        calls.append(list(messages))
        return replies[len(calls) - 1]

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", lambda query, count=5: "老王面馆 人均 45 元")

    answer, _trace = agent.run_agent(
        [{"role": "user", "content": "国贸 50 以内"}],
        city="北京",
        area="国贸",
        max_steps=1,
    )

    assert "010-65888888" not in answer
    assert agent.UNVERIFIED_PHONE_HINT in answer


def _multi_turn_history():
    return [
        {"role": "user", "content": "推荐 3 家。"},
        {"role": "assistant", "content": "1. 老张家常菜 2. 老王面馆 3. 轻食工坊"},
        {"role": "user", "content": "第二家营业到几点？"},
    ]


def test_unverified_hours_are_nudged_to_search(monkeypatch):
    replies = [
        _ok("老王面馆晚上营业到 21:30，建议确认。"),
        _search_call("老王面馆 营业时间"),
        _ok("老王面馆的营业时间暂时查不到，建议看门店信息确认。"),
    ]
    calls = []

    def fake_mimo(messages, tools=None):
        calls.append({"messages": list(messages), "tools": tools})
        return replies[len(calls) - 1]

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", lambda query, count=5: "未找到老王面馆营业时间")

    answer, trace = agent.run_agent(_multi_turn_history(), city="北京", area="国贸")

    assert len(calls) == 3
    assert calls[1]["messages"][-1]["content"] == agent.HOURS_FIRST_REMINDER
    assert any(event["type"] == "tool" for event in trace)
    assert "21:30" not in answer
    assert "查不到" in answer


def test_unverified_hours_are_replaced_if_still_fabricated(monkeypatch):
    calls = []

    def fake_mimo(messages, tools=None):
        calls.append(list(messages))
        return _ok("老王面馆营业到 21:30（10:30–21:30），建议出发前看门店信息确认。")

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)

    answer, _trace = agent.run_agent(_multi_turn_history(), city="北京", area="国贸")

    assert len(calls) == 2
    assert "21:30" not in answer
    assert "10:30" not in answer
    assert "老王面馆" in answer
    assert answer.count(agent.UNVERIFIED_HOURS_HINT) == 3


def test_hours_from_history_are_kept(monkeypatch):
    history = [
        {"role": "user", "content": "推荐 3 家。"},
        {"role": "assistant", "content": "老王面馆营业时间 10:00-22:00。"},
        {"role": "user", "content": "第二家几点关门？"},
    ]
    calls = []

    def fake_mimo(messages, tools=None):
        calls.append(list(messages))
        return _ok("老王面馆晚上 22 点关门。")

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)

    answer, _trace = agent.run_agent(history, city="北京", area="国贸")

    assert len(calls) == 1
    assert answer == "老王面馆晚上 22 点关门。"
    assert agent.UNVERIFIED_HOURS_HINT not in answer


def test_queue_time_note_kept_when_sanitizing_unverified_hours(monkeypatch):
    calls = []
    reply = "老王面馆：\n- 营业：11:00-21:00\n- 缺点：热门店，12 点前后可能要排队。"

    def fake_mimo(messages, tools=None):
        calls.append(list(messages))
        return _ok(reply)

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)

    answer, _trace = agent.run_agent(_multi_turn_history(), city="北京", area="国贸")

    assert len(calls) == 2
    assert "11:00" not in answer
    assert "21:00" not in answer
    assert answer.count(agent.UNVERIFIED_HOURS_HINT) == 2
    assert "12 点前后可能要排队" in answer

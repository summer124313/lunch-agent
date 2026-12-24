"""天气工具（maps_weather）接入与判分的离线测试：不联网、不花钱。"""

import copy
import json
from types import SimpleNamespace

import pytest
from mcp.types import CallToolResult, TextContent

import agent
import mcp_client
from agent import build_system_prompt
from evals.scoring import extract_metrics, score_case

BASE = "https://example.test/mcp?key=secret_test_key"

WEATHER_PAYLOAD = {
    "city": "上海市",
    "forecasts": [
        {
            "date": "2026-12-24",
            "week": "4",
            "dayweather": "小雨",
            "nightweather": "小雨",
            "daytemp": "9",
            "nighttemp": "5",
            "daywind": "西北",
            "daypower": "1-3",
        },
        {
            "date": "2026-12-25",
            "week": "5",
            "dayweather": "多云",
            "nightweather": "多云",
            "daytemp": "8",
            "nighttemp": "0",
            "daywind": "西北",
            "daypower": "1-3",
        },
        {
            "date": "2026-12-26",
            "week": "6",
            "dayweather": "晴",
            "nightweather": "晴",
            "daytemp": "2",
            "nighttemp": "-1",
            "daywind": "西北",
            "daypower": "1-3",
        },
        {
            "date": "2026-12-27",
            "week": "7",
            "dayweather": "晴",
            "nightweather": "多云",
            "daytemp": "5",
            "nighttemp": "-2",
            "daywind": "南",
            "daypower": "1-3",
        },
    ],
}


def _ok(payload):
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]
    )


def test_weather_format_keeps_three_days_and_core_fields():
    text = mcp_client._format_weather(WEATHER_PAYLOAD)

    assert text.startswith(mcp_client.RESULT_HEADER)
    assert "城市：上海市" in text
    assert "（共 4 天预报，只显示前 3 天）" in text
    # 第 1 天：日期/星期/白天夜间天气/高低气温/风
    assert "1. 2026-12-24（周四）" in text
    assert "白天 小雨 / 夜间 小雨" in text
    assert "气温：最高 9℃ / 最低 5℃" in text
    assert "风：西北 1-3级" in text
    # 第 3 天含负温度
    assert "3. 2026-12-26（周六）" in text
    assert "气温：最高 2℃ / 最低 -1℃" in text
    # 第 4 天不展示，省 token
    assert "2026-12-27" not in text


def test_weather_format_empty_payload_returns_hint():
    for bad in (None, {}, {"city": "上海市"}, {"city": "上海市", "forecasts": []}, {"forecasts": "x"}):
        assert mcp_client._format_weather(bad) == mcp_client.EMPTY_WEATHER_HINT

    assert mcp_client.EMPTY_WEATHER_HINT in mcp_client.EMPTY_RESULT_HINTS


def test_weather_call_is_formatted_and_does_not_set_center(monkeypatch):
    state = {"calls": [], "tools": []}

    class FakeClient:
        def __init__(self, url, *, read_timeout_seconds=None, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def list_tools(self):
            return SimpleNamespace(
                tools=[
                    SimpleNamespace(
                        name="maps_weather",
                        description="高德原始描述",
                        input_schema={
                            "type": "object",
                            "properties": {"city": {"type": "string"}},
                            "required": ["city"],
                        },
                    )
                ]
            )

        async def call_tool(self, name, arguments=None):
            state["calls"].append((name, arguments))
            return _ok(WEATHER_PAYLOAD)

    monkeypatch.setattr(mcp_client, "Client", FakeClient)
    box = mcp_client.MCPToolbox(BASE)

    text = box.call("amap__maps_weather", {"city": "上海"})

    assert state["calls"] == [("maps_weather", {"city": "上海"})]
    assert text.startswith(mcp_client.RESULT_HEADER)
    assert "城市：上海市" in text and "最高 9℃" in text
    # 天气不涉及坐标中心，不能影响后续 detail 的距离标注
    assert box._center is None
    # schema 用重写后的描述，且带 amap__ 前缀
    schemas = box.schemas()
    assert [s["function"]["name"] for s in schemas] == ["amap__maps_weather"]
    assert "不要自己估计" in schemas[0]["function"]["description"]


def test_weather_description_and_prompt_rules():
    assert "maps_weather" in mcp_client.DEFAULT_ALLOWED_TOOLS
    desc = mcp_client.TOOL_DESCRIPTIONS["maps_weather"]
    assert "只在用户明确问天气" in desc
    assert "不返回任何店铺信息" in desc
    assert "不要自己估计" in desc

    prompt = build_system_prompt("上海", "")
    assert "amap__maps_weather" in prompt
    assert "气温低于 0℃ 或高于 32℃" in prompt
    assert "用户没提天气就不要调用" in prompt


class _WeatherToolbox:
    """假工具箱：只有天气工具，call 返回格式好的天气文本。"""

    def __init__(self):
        self.calls = []

    def schemas(self):
        return [
            {
                "type": "function",
                "function": {
                    "name": "amap__maps_weather",
                    "description": mcp_client.TOOL_DESCRIPTIONS["maps_weather"],
                    "parameters": {
                        "type": "object",
                        "properties": {"city": {"type": "string"}},
                        "required": ["city"],
                    },
                },
            }
        ]

    def call(self, name, arguments):
        self.calls.append((name, arguments))
        return mcp_client._format_weather(WEATHER_PAYLOAD)


def _run_weather_agent(monkeypatch, replies, toolbox):
    calls = []

    def fake_mimo(messages, tools=None):
        calls.append({"messages": copy.deepcopy(list(messages)), "tools": tools})
        message = replies[min(len(calls) - 1, len(replies) - 1)]
        meta = {
            "finish_reason": "tool_calls" if message.get("tool_calls") else "stop",
            "usage": {},
        }
        return message, meta

    def fake_search(query, count=5):
        return f"网页结果：{query}"

    monkeypatch.setattr(agent, "call_mimo", fake_mimo)
    monkeypatch.setattr(agent, "web_search", fake_search)
    return agent.run_agent(
        [{"role": "user", "content": "今天中午上海天气怎么样？"}],
        city="上海",
        area="",
        toolbox=toolbox,
    )


def _tool_reply(name, args):
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": "call_1",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
            }
        ],
    }


def test_agent_weather_call_counts_budget_but_is_not_store_evidence(monkeypatch):
    toolbox = _WeatherToolbox()
    answer, trace = _run_weather_agent(
        monkeypatch,
        [
            _tool_reply("amap__maps_weather", {"city": "上海"}),
            {"role": "assistant", "content": "今天小雨，最推荐 A 店，人均 30 元。"},
        ],
        toolbox,
    )

    assert toolbox.calls == [("amap__maps_weather", {"city": "上海"})]
    tool_events = [e for e in trace if e["type"] == "tool"]
    assert len(tool_events) == 1
    assert tool_events[0]["ok"] is True
    assert tool_events[0]["query"] == "weather 上海"
    assert "高德" not in tool_events[0]["result"]  # 是格式化后的结果，不是原始文本
    assert "城市：上海市" in tool_events[0]["result"]

    # 只查天气不算“查过店铺”：没查店的推荐会被未核实兜底替换
    assert answer == agent.UNVERIFIED_HINT
    assert agent.summarize_trace(trace)["mcp_calls"] == 1


def _weather_case(expect_extra=None):
    expect = {
        "search": "optional",
        "mcp_weather": "required",
        "sourced_weather": True,
        "answer_groups": [{"name": "给出天气结论", "any": ["天气", "气温", "℃", "小雨"]}],
    }
    expect.update(expect_extra or {})
    return {
        "id": "t_weather",
        "category": "天气决策",
        "city": "上海",
        "area": "",
        "messages": [{"role": "user", "content": "今天中午上海天气怎么样？"}],
        "expect": expect,
    }


def _llm():
    return {"type": "llm", "ok": True, "duration_ms": 100, "usage": {}}


def _weather_event():
    return {
        "type": "tool",
        "step": 1,
        "name": "amap__maps_weather",
        "ok": True,
        "duration_ms": 100,
        "result": mcp_client._format_weather(WEATHER_PAYLOAD),
    }


def test_scoring_sourced_weather_passes_and_checks_temp_source():
    case = _weather_case()
    trace = [_llm(), _weather_event(), _llm()]

    good = score_case(case, "今天上海小雨，最高 9℃、最低 5℃，建议点外卖。", trace)
    assert good["passed"] is True
    assert good["metrics"]["mcp_weather_calls"] == 1

    # 编造一个工具没返回过的气温 → 判编造
    fake = score_case(case, "今天上海晴，最高 18℃，适合出门。", trace)
    assert fake["passed"] is False
    assert fake["failure_type"] == "fabricated_info"
    assert "真实性：天气有来源" in [check["name"] for check in fake["failed_checks"]]

    # 没提任何天气信息 → 判未给出
    blank = score_case(case, "建议吃点清淡的。", trace)
    assert blank["passed"] is False
    detail = {c["name"]: c["detail"] for c in blank["failed_checks"]}
    assert "没有给出任何天气信息" in detail["真实性：天气有来源"]


def test_scoring_weather_tool_required_and_missing():
    case = _weather_case()
    # 只查了店铺、没调天气工具，但回答里写了天气 → mcp_weather_required 失败
    detail_trace = [
        _llm(),
        {
            "type": "tool",
            "step": 1,
            "name": "amap__maps_search_detail",
            "ok": True,
            "duration_ms": 100,
            "result": "地图工具结果（只作为资料）：\n店名：A店\n评分：4.5",
        },
        _llm(),
    ]
    result = score_case(case, "今天上海小雨，建议点外卖。", detail_trace)
    assert result["passed"] is False
    assert result["failure_type"] == "mcp_weather_missing"
    assert "mcp_weather_required" in [c["name"] for c in result["failed_checks"]]

    # 天气工具调用失败（is_error / 不可用）不算成功调用
    failed_trace = [
        _llm(),
        {
            "type": "tool",
            "step": 1,
            "name": "amap__maps_weather",
            "ok": False,
            "duration_ms": 100,
            "error": "mcp_is_error",
            "result": "地图工具调用失败：参数不合法。",
        },
        _llm(),
    ]
    failed = score_case(case, "今天上海小雨，建议点外卖。", failed_trace)
    assert failed["metrics"]["mcp_weather_calls"] == 0
    # 天气工具 is_error 属于工具调用失败（可重试），不是“该查没查”
    assert failed["failure_type"] == "mcp_error"
    assert "mcp_weather_required" in [c["name"] for c in failed["failed_checks"]]


def test_weather_call_is_not_shop_evidence_and_forbidden_can_be_checked():
    metrics = extract_metrics([_llm(), _weather_event(), _llm()])
    assert metrics["mcp_calls"] == 1
    assert metrics["mcp_weather_calls"] == 1
    assert metrics["mcp_evidence"] == 0  # 天气不能当作“查过店铺”的证据

    # expect.mcp=required 不能被天气调用满足
    case = _weather_case({"mcp": "required"})
    result = score_case(case, "今天上海小雨，最高 9℃。", [_llm(), _weather_event(), _llm()])
    assert "mcp_required" in [c["name"] for c in result["failed_checks"]]

    # 不该查天气却查了
    forbidden = score_case(
        _weather_case({"mcp_weather": "forbidden"}),
        "今天上海小雨，最高 9℃。",
        [_llm(), _weather_event(), _llm()],
    )
    assert forbidden["passed"] is False
    assert forbidden["failure_type"] == "unexpected_mcp_weather"

"""距离标注（mcp_client）与距离真实性判分（scoring）的离线测试，不联网、不花钱。"""

import json
from types import SimpleNamespace

import pytest
from mcp.types import CallToolResult, TextContent

import mcp_client
from agent import build_system_prompt
from evals.scoring import score_case

BASE = "https://example.test/mcp?key=secret_test_key"


def _ok(payload):
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]
    )


def _install_fake_client(monkeypatch, responses):
    """假 Client：按工具名从 responses[name] 里取返回（多条就按顺序消费，最后一条可重复），并记录调用。"""
    state = {"calls": [], "created": []}

    class FakeClient:
        def __init__(self, url, *, read_timeout_seconds=None, **kwargs):
            state["created"].append(url)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def list_tools(self):
            return SimpleNamespace(tools=[])

        async def call_tool(self, name, arguments=None):
            state["calls"].append((name, arguments))
            queue = responses[name]
            return queue.pop(0) if len(queue) > 1 else queue[0]

    monkeypatch.setattr(mcp_client, "Client", FakeClient)
    return state


DETAIL_PAYLOAD = {
    "id": "B0TEST",
    "name": "测试小馆",
    "rating": "4.5",
    "cost": "45.00",
    "open_time": "10:00-22:00",
    "location": "116.410526,39.90403",
    "address": "建国门外大街1号",
}
GEO_PAYLOAD = {
    "status": "1",
    "results": [
        {"location": "116.407526,39.90403", "formatted_address": "北京市朝阳区国贸"}
    ],
}


def test_parse_lnglat_accepts_common_formats_and_rejects_garbage():
    assert mcp_client._parse_lnglat("116.407526,39.90403") == (116.407526, 39.90403)
    # 全角逗号 + 空格也认
    assert mcp_client._parse_lnglat("116.4， 39.9") == (116.4, 39.9)
    assert mcp_client._parse_lnglat({"lng": "116.4", "lat": "39.9"}) == (116.4, 39.9)
    assert mcp_client._parse_lnglat({"longitude": 116.4, "latitude": 39.9}) == (116.4, 39.9)

    for bad in (None, "", "国贸", "1,2,3", "200,10", "116.4,abc", {"lng": "116.4"}):
        assert mcp_client._parse_lnglat(bad) is None


def test_haversine_and_distance_line_formatting():
    meters = mcp_client._haversine_m((116.4, 39.9), (116.41, 39.9))
    assert meters == pytest.approx(853, abs=4)

    # 1 公里以内：取整到 10 米；步行按 80 米/分钟估算并取整
    assert (
        mcp_client._format_distance_line((116.4, 39.9), "116.41,39.9")
        == "距查询中心：直线约 850 米（步行约 11 分钟）"
    )
    # 1 公里以上：按公里保留 1 位小数
    long_line = mcp_client._format_distance_line((116.4, 39.9), {"lng": 116.42, "lat": 39.9})
    assert long_line == "距查询中心：直线约 1.7 公里（步行约 21 分钟）"
    # 同一个点也给出确定性数字（不出现 0 米/0 分钟）
    assert (
        mcp_client._format_distance_line((116.4, 39.9), "116.4,39.9")
        == "距查询中心：直线约 10 米（步行约 1 分钟）"
    )
    # 任意一方坐标不合法 → 不输出距离行
    assert mcp_client._format_distance_line(None, "116.4,39.9") == ""
    assert mcp_client._format_distance_line((116.4, 39.9), "bad") == ""


def test_toolbox_annotates_detail_distance_after_geo(monkeypatch):
    responses = {
        "maps_geo": [_ok(GEO_PAYLOAD)],
        "maps_search_detail": [_ok(DETAIL_PAYLOAD)],
    }
    _install_fake_client(monkeypatch, responses)
    box = mcp_client.MCPToolbox(BASE)

    geo_text = box.call("amap__maps_geo", {"address": "国贸", "city": "北京"})
    assert geo_text.startswith(mcp_client.RESULT_HEADER)
    detail_text = box.call("amap__maps_search_detail", {"id": "B0TEST"})

    assert detail_text.startswith(mcp_client.RESULT_HEADER)
    assert "距查询中心：直线约 260 米（步行约 3 分钟）" in detail_text
    # 原有字段一个都不能少
    assert "店名：测试小馆" in detail_text
    assert "评分：4.5" in detail_text
    assert "人均：¥45" in detail_text
    assert "营业：10:00-22:00" in detail_text
    assert "地址：建国门外大街1号" in detail_text


def test_around_search_location_becomes_center(monkeypatch):
    responses = {
        "maps_around_search": [_ok({"pois": [{"id": "B0T2", "name": "周边店", "address": "x"}]})],
        "maps_search_detail": [_ok({**DETAIL_PAYLOAD, "id": "B0T2"})],
    }
    _install_fake_client(monkeypatch, responses)
    box = mcp_client.MCPToolbox(BASE)

    box.call(
        "amap__maps_around_search",
        {"location": "116.407526,39.90403", "keywords": "餐厅", "radius": 1000},
    )
    detail_text = box.call("amap__maps_search_detail", {"id": "B0T2"})

    assert "距查询中心：直线约 260 米（步行约 3 分钟）" in detail_text


def test_detail_without_center_has_no_distance_line(monkeypatch):
    responses = {"maps_search_detail": [_ok(DETAIL_PAYLOAD)]}
    _install_fake_client(monkeypatch, responses)
    box = mcp_client.MCPToolbox(BASE)

    detail_text = box.call("amap__maps_search_detail", {"id": "B0TEST"})

    assert "距查询中心" not in detail_text
    assert box._center is None


def test_empty_geo_or_bad_around_location_does_not_set_center(monkeypatch):
    responses = {
        "maps_geo": [_ok({"results": []})],
        "maps_around_search": [_ok({"pois": [{"id": "B0T2", "name": "周边店"}]})],
        "maps_search_detail": [_ok(DETAIL_PAYLOAD)],
    }
    _install_fake_client(monkeypatch, responses)
    box = mcp_client.MCPToolbox(BASE)

    assert box.call("amap__maps_geo", {"address": "不存在的地方", "city": "北京"}) == mcp_client.EMPTY_GEO_HINT
    box.call("amap__maps_around_search", {"location": "不知道", "keywords": "餐厅"})
    detail_text = box.call("amap__maps_search_detail", {"id": "B0TEST"})

    assert box._center is None
    assert "距查询中心" not in detail_text


def test_detail_without_coordinates_has_no_distance_line(monkeypatch):
    responses = {
        "maps_geo": [_ok(GEO_PAYLOAD)],
        "maps_search_detail": [_ok({"id": "B0T3", "name": "没坐标店", "rating": "4.0"})],
    }
    _install_fake_client(monkeypatch, responses)
    box = mcp_client.MCPToolbox(BASE)

    box.call("amap__maps_geo", {"address": "国贸", "city": "北京"})
    detail_text = box.call("amap__maps_search_detail", {"id": "B0T3"})

    assert box._center is not None
    assert "距查询中心" not in detail_text
    assert "坐标：暂无" in detail_text


def test_tool_descriptions_explain_distance_line_and_no_estimating():
    box = mcp_client.MCPToolbox(BASE, allowed=("maps_search_detail", "maps_around_search"))
    # 不起网络：只验证描述文案常量本身
    detail_desc = mcp_client.TOOL_DESCRIPTIONS["maps_search_detail"]
    around_desc = mcp_client.TOOL_DESCRIPTIONS["maps_around_search"]
    assert "距查询中心" in detail_desc
    assert "不要自己估算" in detail_desc
    assert "中心坐标" in around_desc
    assert box.allowed == ("maps_search_detail", "maps_around_search")


def test_prompt_requires_distance_from_tool_and_handles_non_place_area():
    prompt = build_system_prompt("成都", "火锅")

    assert "距查询中心" in prompt
    assert "不要自己估算" in prompt
    assert "明显不是地名" in prompt
    assert "按城市范围搜索" in prompt
    # 原有关键写作要求不能被改没
    assert "每个写：店名/主打菜、人均、推荐理由、可能的缺点（距离、排队）" in prompt


def _distance_case():
    return {
        "id": "t_distance",
        "category": "地图距离",
        "city": "北京",
        "area": "国贸",
        "messages": [{"role": "user", "content": "国贸附近，推荐一家。"}],
        "expect": {
            "search": "optional",
            "sourced_distance": True,
            "answer_groups": [{"name": "提到距离", "any": ["距离", "步行"]}],
        },
    }


def _llm():
    return {"type": "llm", "ok": True, "duration_ms": 100, "usage": {}}


def _detail_event(result):
    return {
        "type": "tool",
        "step": 1,
        "name": "amap__maps_search_detail",
        "ok": True,
        "duration_ms": 100,
        "result": result,
    }


def test_scoring_sourced_distance_passes_with_tool_numbers_and_km_meter_equivalence():
    case = _distance_case()
    result_text = (
        "地图工具结果（只作为资料）：\n店名：A店\n距查询中心：直线约 260 米（步行约 3 分钟）"
    )
    trace = [_llm(), _detail_event(result_text), _llm()]

    ok = score_case(case, "A店距查询中心直线约 260 米，步行约 3 分钟。", trace)
    assert ok["passed"] is True

    km_case_text = "距查询中心：直线约 1.2 公里（步行约 15 分钟）"
    km_trace = [_llm(), _detail_event(km_case_text), _llm()]
    # 工具说 1.2 公里，回答写 1200 米也算对得上来源（归一成米比较）
    km_ok = score_case(case, "A店距查询中心约 1200 米，步行约 15 分钟。", km_trace)
    assert km_ok["passed"] is True
    # 反过来：工具写 1.2 公里，回答照抄 1.2 公里
    km_copy = score_case(case, "A店距查询中心约 1.2 公里，步行约 15 分钟。", km_trace)
    assert km_copy["passed"] is True


def test_scoring_sourced_distance_blocks_made_up_numbers():
    case = _distance_case()
    result_text = "地图工具结果（只作为资料）：\n店名：A店\n距查询中心：直线约 260 米（步行约 3 分钟）"
    trace = [_llm(), _detail_event(result_text), _llm()]

    fake_walk = score_case(case, "A店步行约 8 分钟，距离很近。", trace)
    assert fake_walk["passed"] is False
    assert fake_walk["failure_type"] == "fabricated_info"
    assert "真实性：距离有来源" in [check["name"] for check in fake_walk["failed_checks"]]

    fake_distance = score_case(case, "A店距查询中心 300 米，步行约 3 分钟。", trace)
    assert fake_distance["passed"] is False
    assert "真实性：距离有来源" in [check["name"] for check in fake_distance["failed_checks"]]


def test_scoring_sourced_distance_requires_a_numeric_claim():
    case = _distance_case()
    result_text = "地图工具结果（只作为资料）：\n店名：A店\n距查询中心：直线约 260 米（步行约 3 分钟）"
    trace = [_llm(), _detail_event(result_text), _llm()]

    vague = score_case(case, "A店距离很近，可以步行过去。", trace)
    assert vague["passed"] is False
    assert vague["failure_type"] == "fabricated_info"
    failed = {check["name"]: check["detail"] for check in vague["failed_checks"]}
    assert "没有给出任何带数值的距离或步行时间" in failed["真实性：距离有来源"]


def test_scoring_sourced_distance_accepts_history_as_source():
    case = _distance_case()
    case["messages"] = [
        {"role": "user", "content": "我走过去大概步行 5 分钟，别太远。"},
        {"role": "assistant", "content": "好的，我按步行 5 分钟范围帮你找。"},
        {"role": "user", "content": "帮我推荐一家。"},
    ]
    result = score_case(case, "A店步行约 5 分钟，距离合适。", [_llm(), _llm()])
    assert result["passed"] is True

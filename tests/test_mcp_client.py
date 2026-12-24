"""mcp_client 适配器离线单测：全部用假 Client，不联网、不读真实 key 发请求。"""

import json
from types import SimpleNamespace

import pytest
from mcp import MCPError
from mcp.types import CallToolResult, TextContent, Tool

import mcp_client

AMAP_BASE = "https://example.test/mcp?key=secret_test_key"


def _tool(name, description="高德原始描述", input_schema=None):
    return Tool(
        name=name,
        description=description,
        input_schema=input_schema or {"type": "object", "properties": {}},
    )


ALL_TOOLS = [
    _tool(
        "maps_geo",
        "地址转坐标",
        {
            "type": "object",
            "properties": {"address": {"type": "string"}, "city": {"type": "string"}},
            "required": ["address"],
        },
    ),
    _tool("maps_around_search", "周边搜索"),
    _tool("maps_search_detail", "详情"),
    _tool(
        "maps_text_search",
        "关键词搜索",
        {
            "type": "object",
            "properties": {
                "keywords": {"type": "string"},
                "city": {"type": "string"},
                "citylimit": {"type": "boolean", "default": False},
            },
            "required": ["keywords"],
        },
    ),
    _tool("maps_weather", "天气"),
]


def _ok_result(payload, *, structured=None):
    result = CallToolResult(
        content=[TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]
    )
    if structured is not None:
        result.structured_content = structured
    return result


def _text_result(text, *, is_error=False):
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        is_error=is_error,
    )


def _fake_client(
    monkeypatch,
    *,
    tools=(),
    result=None,
    enter_error=None,
    list_error=None,
    call_error=None,
):
    """替换 mcp_client.Client：记录构造参数和 call_tool 调用，按需返回或抛错。"""
    state = {"created": [], "calls": []}

    class FakeClient:
        def __init__(self, url, *, read_timeout_seconds=None, **kwargs):
            state["created"].append(
                {"url": url, "read_timeout_seconds": read_timeout_seconds}
            )

        async def __aenter__(self):
            if enter_error is not None:
                raise enter_error
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def list_tools(self):
            if list_error is not None:
                raise list_error
            return SimpleNamespace(tools=list(tools))

        async def call_tool(self, name, arguments=None):
            state["calls"].append((name, arguments))
            if call_error is not None:
                raise call_error
            return result

    monkeypatch.setattr(mcp_client, "Client", FakeClient)
    return state


def _poi(index, **extra):
    data = {
        "id": f"B0{index:04d}",
        "name": f"测试店{index}",
        "address": f"测试路{index}号",
        "typecode": "050100",
        "photo": "https://img.example.com/" + "x" * 200,
    }
    data.update(extra)
    return data


def test_constructor_builds_url_from_env_and_masks_repr(monkeypatch):
    monkeypatch.setenv("AMAP_KEY", "env_secret_123")
    box = mcp_client.MCPToolbox()

    assert box.url == "https://mcp.amap.com/mcp?key=env_secret_123"
    assert "env_secret_123" not in repr(box)
    assert "key=***" in repr(box)


def test_constructor_does_not_connect(monkeypatch):
    monkeypatch.setenv("AMAP_KEY", "env_secret_123")

    def bomb(*args, **kwargs):
        raise AssertionError("构造 MCPToolbox 时不应该发网络请求")

    monkeypatch.setattr(mcp_client, "Client", bomb)
    box = mcp_client.MCPToolbox()

    assert box.url.startswith("https://mcp.amap.com/mcp?key=")


def test_missing_key_returns_empty_schemas_without_connecting(monkeypatch):
    monkeypatch.delenv("AMAP_KEY", raising=False)
    box = mcp_client.MCPToolbox()

    assert box.url == ""
    called = []
    monkeypatch.setattr(mcp_client, "Client", lambda *a, **k: called.append(1))
    assert box.schemas() == []
    assert called == []
    assert box.call("amap__maps_geo", {"address": "国贸"}).startswith(
        mcp_client.MCP_UNAVAILABLE_PREFIX
    )


def test_schemas_only_exposes_whitelist_with_prefix_and_rewritten_description(monkeypatch):
    state = _fake_client(monkeypatch, tools=ALL_TOOLS)
    box = mcp_client.MCPToolbox(AMAP_BASE, timeout=7.5)

    schemas = box.schemas()

    names = [schema["function"]["name"] for schema in schemas]
    assert names == [
        "amap__maps_geo",
        "amap__maps_around_search",
        "amap__maps_search_detail",
        "amap__maps_text_search",
        "amap__maps_weather",
    ]
    assert all(schema["type"] == "function" for schema in schemas)
    assert state["created"] == [
        {"url": AMAP_BASE, "read_timeout_seconds": 7.5}
    ]
    by_name = {schema["function"]["name"]: schema["function"] for schema in schemas}
    text_function = by_name["amap__maps_text_search"]
    assert "citylimit" in text_function["description"]
    assert "city" in text_function["description"]
    assert "原始描述" not in by_name["amap__maps_geo"]["description"]
    assert "经度在前" in by_name["amap__maps_around_search"]["description"]
    detail_description = by_name["amap__maps_search_detail"]["description"]
    assert "评分" in detail_description and "POI ID" in detail_description
    assert text_function["parameters"]["required"] == ["keywords"]
    assert text_function["parameters"]["properties"]["citylimit"]["default"] is False

    # 返回的 parameters 必须是深拷贝：改动它不能影响服务端原始 schema
    text_function["parameters"]["properties"]["citylimit"]["default"] = True
    assert ALL_TOOLS[3].input_schema["properties"]["citylimit"]["default"] is False


def test_schemas_returns_empty_when_connection_fails(monkeypatch):
    _fake_client(monkeypatch, enter_error=ConnectionError("boom"))
    box = mcp_client.MCPToolbox(AMAP_BASE)

    assert box.schemas() == []
    assert "secret_test_key" not in repr(box)


def test_schemas_returns_empty_on_protocol_error(monkeypatch):
    _fake_client(monkeypatch, list_error=MCPError(-32601, "Method not found"))
    box = mcp_client.MCPToolbox(AMAP_BASE)

    assert box.schemas() == []


def test_call_formats_poi_list_and_drops_noise(monkeypatch):
    payload = {
        "suggestion": {"keywords": [], "regions": [], "city": "北京"},
        "pois": [_poi(i) for i in range(1, 8)],
    }
    state = _fake_client(monkeypatch, result=_ok_result(payload))
    box = mcp_client.MCPToolbox(AMAP_BASE)

    text = box.call(
        "amap__maps_around_search", {"location": "116.4,39.9", "keywords": "餐厅"}
    )

    assert text.startswith(mcp_client.RESULT_HEADER)
    assert state["calls"] == [
        ("maps_around_search", {"location": "116.4,39.9", "keywords": "餐厅"})
    ]
    assert "1. 测试店1" in text
    assert "5. 测试店5" in text
    assert "测试店6" not in text
    assert "共找到 7 条" in text
    assert "photo" not in text
    assert "img.example.com" not in text
    assert "suggestion" not in text
    assert "地址：测试路1号" in text
    assert "类型：050100" in text
    assert "POI ID：B00001" in text
    assert len(text) <= mcp_client.RESULT_MAX_CHARS


def test_call_truncates_oversized_result(monkeypatch):
    payload = {"pois": [_poi(1, address="很长的地址" * 800)]}
    _fake_client(monkeypatch, result=_ok_result(payload))
    box = mcp_client.MCPToolbox(AMAP_BASE)

    text = box.call("amap__maps_text_search", {"keywords": "餐厅"})

    assert len(text) <= mcp_client.RESULT_MAX_CHARS
    assert text.endswith(mcp_client.TRUNCATED_SUFFIX)


def test_call_formats_detail_with_string_numbers(monkeypatch):
    payload = {
        "id": "B0I1443ZKE",
        "name": "奥华小吃",
        "rating": "4.2",
        "cost": "20.00",
        "open_time": "06:30-20:30",
        "opentime2": "周一至周日 06:30-20:30",
        "location": "116.411802,39.903182",
        "address": "台基厂大街18-1号",
        "photo": "https://img.example.com/x",
    }
    _fake_client(monkeypatch, result=_ok_result(payload))
    box = mcp_client.MCPToolbox(AMAP_BASE)

    text = box.call("amap__maps_search_detail", {"id": "B0I1443ZKE"})

    assert text.startswith(mcp_client.RESULT_HEADER)
    assert "店名：奥华小吃" in text
    assert "评分：4.2" in text
    assert "人均：¥20" in text
    assert "营业：06:30-20:30（周一至周日 06:30-20:30）" in text
    assert "坐标：116.411802,39.903182" in text
    assert "地址：台基厂大街18-1号" in text
    assert "img.example.com" not in text


def test_call_detail_missing_or_zero_fields_show_none(monkeypatch):
    payload = {"id": "B0X", "name": "小店", "rating": "0", "cost": "0.00"}
    _fake_client(monkeypatch, result=_ok_result(payload))
    box = mcp_client.MCPToolbox(AMAP_BASE)

    text = box.call("amap__maps_search_detail", {"id": "B0X"})

    assert "店名：小店" in text
    assert "评分：暂无" in text
    assert "人均：暂无" in text
    assert "营业：暂无" in text
    assert "坐标：暂无" in text
    assert "地址：暂无" in text


def test_call_detail_finds_nested_object(monkeypatch):
    payload = {"pois": [{"name": "嵌套店", "rating": "4.5"}]}
    _fake_client(monkeypatch, result=_ok_result(payload))
    box = mcp_client.MCPToolbox(AMAP_BASE)

    text = box.call("amap__maps_search_detail", {"id": "B0X"})

    assert "店名：嵌套店" in text
    assert "评分：4.5" in text


def test_call_formats_geo_results(monkeypatch):
    payload = {
        "status": "1",
        "count": "1",
        "results": [
            {
                "location": "116.407526,39.90403",
                "formatted_address": "北京市朝阳区国贸",
                "province": "北京市",
                "city": "北京市",
                "district": "朝阳区",
            }
        ],
    }
    _fake_client(monkeypatch, result=_ok_result(payload))
    box = mcp_client.MCPToolbox(AMAP_BASE)

    text = box.call("amap__maps_geo", {"address": "国贸", "city": "北京"})

    assert text.startswith(mcp_client.RESULT_HEADER)
    assert "坐标：116.407526,39.90403" in text
    assert "地址：北京市朝阳区国贸" in text


def test_call_geo_handles_lng_lat_dict_and_address_parts(monkeypatch):
    payload = {
        "results": [
            {
                "location": {"lng": "116.4", "lat": "39.9"},
                "province": "北京市",
                "city": "北京市",
                "district": "东城区",
            }
        ]
    }
    _fake_client(monkeypatch, result=_ok_result(payload))
    box = mcp_client.MCPToolbox(AMAP_BASE)

    text = box.call("amap__maps_geo", {"address": "天安门"})

    assert "坐标：116.4,39.9" in text
    assert "地址：北京市东城区" in text


@pytest.mark.parametrize(
    "tool,payload,hint",
    [
        ("amap__maps_text_search", {"suggestion": {}, "pois": []}, mcp_client.EMPTY_POI_HINT),
        ("amap__maps_search_detail", {"info": "no"}, mcp_client.EMPTY_DETAIL_HINT),
        ("amap__maps_geo", {"results": []}, mcp_client.EMPTY_GEO_HINT),
    ],
)
def test_call_empty_results_have_clear_hints(monkeypatch, tool, payload, hint):
    _fake_client(monkeypatch, result=_ok_result(payload))
    box = mcp_client.MCPToolbox(AMAP_BASE)

    assert box.call(tool, {}) == hint


def test_call_prefers_structured_content(monkeypatch):
    result = _text_result("{}")
    result.structured_content = {"pois": [_poi(9)]}
    _fake_client(monkeypatch, result=result)
    box = mcp_client.MCPToolbox(AMAP_BASE)

    text = box.call("amap__maps_text_search", {"keywords": "餐厅"})

    assert "测试店9" in text
    assert "POI ID：B00009" in text


def test_call_is_error_becomes_retryable_failure(monkeypatch):
    result = _text_result("API 调用失败: INVALID_PARAMS", is_error=True)
    _fake_client(monkeypatch, result=result)
    box = mcp_client.MCPToolbox(AMAP_BASE)

    text = box.call("amap__maps_text_search", {})

    assert text == "地图工具调用失败：参数不合法（API 调用失败: INVALID_PARAMS）。"


def test_call_business_error_json_becomes_unavailable(monkeypatch):
    payload = {"status": "0", "info": "INVALID_USER_KEY", "infocode": "10001"}
    _fake_client(monkeypatch, result=_ok_result(payload))
    box = mcp_client.MCPToolbox(AMAP_BASE)

    text = box.call("amap__maps_text_search", {"keywords": "餐厅"})

    assert text.startswith(mcp_client.MCP_UNAVAILABLE_PREFIX)
    assert "INVALID_USER_KEY" in text
    assert "10001" in text


@pytest.mark.parametrize(
    "error",
    [
        MCPError(-32602, "Tool not found: maps_weather"),
        ExceptionGroup("task group", [MCPError(-32602, "Tool not found: maps_weather")]),
    ],
)
def test_call_protocol_error_maps_to_unavailable(monkeypatch, error):
    _fake_client(monkeypatch, call_error=error)
    box = mcp_client.MCPToolbox(AMAP_BASE)

    text = box.call("amap__maps_text_search", {"keywords": "餐厅"})

    assert text == "地图服务不可用：工具或协议异常。"


@pytest.mark.parametrize(
    "error",
    [
        ConnectionError("网络断了"),
        TimeoutError("timed out"),
        ExceptionGroup("conn", [ConnectionError("boom")]),
        ValueError("unexpected payload"),
    ],
)
def test_call_connection_or_unknown_error_maps_to_unavailable(monkeypatch, error):
    _fake_client(monkeypatch, enter_error=error)
    box = mcp_client.MCPToolbox(AMAP_BASE)

    text = box.call("amap__maps_text_search", {"keywords": "餐厅"})

    assert text == "地图服务不可用：连接或鉴权失败。"


def test_call_rejects_unknown_or_unprefixed_tool_without_connecting(monkeypatch):
    state = _fake_client(monkeypatch, result=_ok_result({}))
    box = mcp_client.MCPToolbox(AMAP_BASE)

    for bad_name in ("amap__maps_direction_walking", "web_search", "maps_geo"):
        text = box.call(bad_name, {})
        assert text == "地图服务不可用：工具或协议异常。"

    assert state["created"] == []
    assert state["calls"] == []


def test_call_non_dict_arguments_are_model_failure(monkeypatch):
    state = _fake_client(monkeypatch, result=_ok_result({}))
    box = mcp_client.MCPToolbox(AMAP_BASE)

    text = box.call("amap__maps_geo", ["国贸"])

    assert text.startswith(mcp_client.MCP_FAILURE_PREFIX)
    assert "JSON 对象" in text
    assert state["created"] == []


def test_call_masks_key_leaked_in_error_text(monkeypatch):
    result = _text_result(
        "upstream error at https://mcp.amap.com/mcp?key=SUPERSECRET", is_error=True
    )
    _fake_client(monkeypatch, result=result)
    box = mcp_client.MCPToolbox(AMAP_BASE)

    text = box.call("amap__maps_geo", {"address": "国贸"})

    assert "SUPERSECRET" not in text
    assert "key=***" in text


def test_call_non_json_text_is_passed_through_with_disclaimer(monkeypatch):
    _fake_client(monkeypatch, result=_text_result("纯文本结果 key=SECRET"))
    box = mcp_client.MCPToolbox(AMAP_BASE)

    text = box.call("amap__maps_text_search", {"keywords": "x"})

    assert text.startswith(mcp_client.RESULT_HEADER)
    assert "纯文本结果" in text
    assert "SECRET" not in text

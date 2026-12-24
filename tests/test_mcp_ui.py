"""CP4：app.py 接入地图工具箱的界面行为（离线，用 Streamlit AppTest）。"""

import agent
import mcp_client
from streamlit.testing.v1 import AppTest

from test_app_ui import APP_PATH, _llm_event, _login, _prepare_env, _tool_event


class FakeToolbox:
    created = 0

    def __init__(self, *args, **kwargs):
        FakeToolbox.created += 1

    def schemas(self):
        return []

    def call(self, name, arguments):
        return ""


def _make_app(monkeypatch, responder, **env_overrides):
    calls = []

    def fake_run_agent(messages, city, area, **kwargs):
        calls.append(
            {
                "messages": [dict(item) for item in messages],
                "city": city,
                "area": area,
                "has_toolbox": "toolbox" in kwargs,
                "toolbox": kwargs.get("toolbox"),
            }
        )
        return responder(messages, city, area)

    monkeypatch.setattr(agent, "run_agent", fake_run_agent)
    _prepare_env(monkeypatch, **env_overrides)
    app = AppTest.from_file(str(APP_PATH), default_timeout=20)
    _login(app)
    return app, calls


def test_app_creates_toolbox_per_turn_and_renders_map_trace(monkeypatch):
    FakeToolbox.created = 0
    monkeypatch.setattr(mcp_client, "MCPToolbox", FakeToolbox)

    trace = [
        _llm_event(),
        _tool_event(
            name="amap__maps_geo",
            query="geo 北京 国贸",
            result="地图工具结果（只作为资料）：\n坐标：116.458850,39.909860",
        ),
        _tool_event(
            name="amap__maps_around_search",
            query="around 116.458850,39.909860 餐厅 800m",
            result="地图工具结果（只作为资料）：\n1. 测试店",
        ),
        _tool_event(
            name="amap__maps_search_detail",
            query="detail B01",
            ok=False,
            error="mcp_is_error",
            result="地图工具调用失败：参数不合法（API 调用失败：INVALID_PARAMS）。",
        ),
        _tool_event(
            name="amap__maps_search_detail",
            query="detail B02",
            ok=False,
            error="mcp_step_limit",
            result="这一轮的地图工具调用次数已达上限（最多 2 个），这次没有执行。",
        ),
    ]

    app, calls = _make_app(monkeypatch, lambda m, c, a: ("推荐测试店。", trace))
    app.run()
    app.chat_input[0].set_value("国贸 50 午饭").run()

    assert not app.exception
    # 每轮问答现建一个工具箱并传给 run_agent（不是模块导入时建）
    assert FakeToolbox.created == 1
    assert len(calls) == 1
    assert calls[0]["has_toolbox"] is True
    assert isinstance(calls[0]["toolbox"], FakeToolbox)

    # 答案下方 caption：地图查询摘要一起展示，不再说“没有调用搜索”
    captions = [item.value for item in app.caption if "本次查询" in item.value]
    assert captions == [
        "🔎 本次查询：`geo 北京 国贸` ｜ `around 116.458850,39.909860 餐厅 800m`"
    ]
    assert not any("没有调用搜索" in item.value for item in app.caption)

    # 轨迹：成功的显示查询摘要；is_error 是“执行失败”；预算拦截是“未执行”
    rendered = "\n".join(item.value for item in app.markdown)
    assert "工具 `amap__maps_geo`" in rendered
    assert "查询：`geo 北京 国贸`" in rendered
    assert "未执行（`mcp_step_limit`）" in rendered
    assert "执行失败（`mcp_is_error`）" in rendered
    assert "执行失败" not in next(
        line for line in rendered.splitlines() if "amap__maps_geo" in line
    )

    summary = agent.summarize_trace(trace)
    assert summary["llm_calls"] == 1
    assert summary["searches"] == 0
    assert summary["mcp_calls"] == 2
    assert summary["errors"] == 2


def test_toolbox_creation_failure_degrades_to_web_only(monkeypatch):
    def broken_toolbox(*args, **kwargs):
        raise RuntimeError("缺少 AMAP_KEY 配置")

    monkeypatch.setattr(mcp_client, "MCPToolbox", broken_toolbox)

    trace = [
        _llm_event(),
        _tool_event(query="国贸 午饭", result="网页搜索结果"),
    ]
    app, calls = _make_app(monkeypatch, lambda m, c, a: ("推荐 A 店。", trace))
    app.run()
    app.chat_input[0].set_value("国贸 50 午饭").run()

    assert not app.exception
    assert len(calls) == 1
    assert calls[0]["has_toolbox"] is True
    assert calls[0]["toolbox"] is None  # 构造失败就传 None，退化为纯 web_search
    assert any("推荐 A 店。" in item.value for item in app.markdown)
    captions = [item.value for item in app.caption if "本次查询" in item.value]
    assert captions == ["🔎 本次查询：`国贸 午饭`"]


def test_sidebar_hints_that_area_is_a_place_not_a_cuisine(monkeypatch):
    app, _calls = _make_app(monkeypatch, lambda m, c, a: ("推荐 A 店。", [_llm_event()]))

    captions = [item.value for item in app.caption]
    assert any("只填地名" in text and "菜系/口味" in text for text in captions)


def test_summarize_trace_separates_web_searches_and_map_calls():
    trace = [
        _llm_event(),
        _tool_event(query="国贸 午饭"),
        _tool_event(name="amap__maps_geo", query="geo 北京 国贸"),
        _tool_event(name="amap__maps_around_search", query="around 116.4,39.9 餐厅"),
        _tool_event(
            name="amap__maps_search_detail",
            query="detail B01",
            ok=False,
            error="mcp_is_error",
        ),
    ]

    summary = agent.summarize_trace(trace)

    assert summary["searches"] == 1
    assert summary["mcp_calls"] == 2  # 只算成功的地图调用
    assert summary["errors"] == 1

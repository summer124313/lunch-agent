"""阶段 2 探针：用 mcp Python SDK (v2) 直连高德 MCP Server。

只做四件事：
  A. list_tools：看服务端暴露了哪些工具、input_schema 长什么样
  B. call_tool（正常）：调 maps_text_search，看结果在 content 还是 structured_content
  C. call_tool（故意调错）：缺必填参数 / 不存在的工具，看是抛异常还是 is_error
  D.（选做）maps_search_detail：确认评分 / 人均 / 营业时间 / 坐标能否在 Python 侧拿到

运行：
  & "C:\\Users\\Tdsheep\\anaconda3\\python.exe" -X utf8 mcp_probe.py
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import anyio
from dotenv import load_dotenv
from mcp import Client
from mcp.types import TextContent

load_dotenv(Path(__file__).with_name(".env"))

KEY_MASK = re.compile(r"(key=)[^&\s\"']+")


def _mask(text: object) -> str:
    """把 URL / 报错里的 key 打码，避免贴给别人时泄露。"""
    return KEY_MASK.sub(r"\1***", str(text))


def _build_url() -> str:
    key = os.getenv("AMAP_KEY", "").strip()
    if not key:
        raise SystemExit("没有找到 AMAP_KEY，请检查 .env 是否配置了 AMAP_KEY=...。")
    return f"https://mcp.amap.com/mcp?key={key}"


def _texts(result: Any) -> list[str]:
    """只取 TextContent 的文字；其他 block 类型（图片等）忽略。"""
    return [
        block.text
        for block in (result.content or [])
        if isinstance(block, TextContent)
    ]


def _parse_json(texts: list[str]) -> Any | None:
    """从文本 block 里尝试解析 JSON；解析不出来返回 None。"""
    for text in texts:
        try:
            return json.loads(text)
        except (TypeError, ValueError):
            continue
    return None


def _describe_result(result: Any, head: int = 300) -> Any:
    """打印 CallToolResult 的三个部分，并返回解析出的 JSON（如有）。"""
    texts = _texts(result)
    blocks = [type(block).__name__ for block in (result.content or [])]
    sc = result.structured_content

    print("is_error:", result.is_error)
    print("content block 类型:", blocks or "（空）")
    print("structured_content 类型:", type(sc).__name__)
    if isinstance(sc, dict):
        print("structured_content 顶层 keys:", list(sc.keys()))
    print(f"text[:{head}]:", _mask(" | ".join(texts))[:head])

    data = sc if isinstance(sc, dict) else _parse_json(texts)
    if isinstance(data, dict):
        print("解析后的顶层 keys:", list(data.keys()))
    elif isinstance(data, list):
        print("解析后的类型: list，长度", len(data))
    else:
        print("解析后的结果: 没有解析出 JSON")
    return data


async def section_a(client: Client) -> None:
    """段 A：连接信息 + 工具清单。"""
    print("\n=== A. 连接信息与工具清单（tools/list） ===")
    info = client.server_info
    print("server_info.name:", getattr(info, "name", None) if info else None)
    print("protocol_version:", getattr(client, "protocol_version", None))
    caps = client.server_capabilities
    print("capabilities.tools:", "有" if getattr(caps, "tools", None) else "无")

    res = await client.list_tools()
    tools = res.tools
    print("工具总数:", len(tools))
    print("-" * 60)
    for tool in tools:
        desc = " ".join((tool.description or "").split())[:60]
        schema_preview = str(tool.input_schema)[:300].replace("\n", " ")
        print(f"- {tool.name} | {desc or '（无描述）'} | {schema_preview}")

    print("-" * 60)
    tool = next((t for t in tools if t.name == "maps_text_search"), None)
    if tool is None:
        print("没找到 maps_text_search（名字可能变了），实际工具名见上面列表。")
        return
    print("[maps_text_search] 完整 input_schema：")
    print(json.dumps(tool.input_schema, ensure_ascii=False, indent=2))
    required = (tool.input_schema or {}).get("required")
    print("required:", required)


async def section_b(client: Client) -> None:
    """段 B：正常调用 maps_text_search。"""
    print("\n=== B. 正常调用 maps_text_search（tools/call） ===")
    result = await client.call_tool(
        "maps_text_search",
        {"keywords": "餐厅", "city": "北京"},
    )
    data = _describe_result(result)

    pois = data.get("pois") if isinstance(data, dict) else data
    if isinstance(pois, list):
        print("pois 数量:", len(pois))
        if pois and isinstance(pois[0], dict):
            print("第一条 POI 的 keys:", list(pois[0].keys()))


async def call_expecting_error(
    client: Client,
    label: str,
    name: str,
    arguments: dict[str, Any],
) -> None:
    """段 C 的一次故意调错：拿到结果或异常都如实打印。"""
    print(f"\n--- {label}: call_tool({name!r}, {arguments}) ---")
    try:
        result = await client.call_tool(name, arguments)
    except Exception as exc:
        print("结果: 抛异常（没有返回 CallToolResult）")
        print("异常类名:", type(exc).__name__)
        print("异常信息[:300]:", _mask(exc)[:300])
    else:
        print("结果: 没有抛异常，返回了 CallToolResult")
        print("is_error:", result.is_error)
        blocks = [type(block).__name__ for block in (result.content or [])]
        print("content block 类型:", blocks or "（空）")
        print("content 文字[:300]:", _mask(" | ".join(_texts(result)))[:300])


async def section_d(client: Client) -> None:
    """段 D（选做）：用阶段 1 的 POI ID 调详情，看四个关键字段。"""
    print("\n=== D. maps_search_detail 取评分/人均/营业时间/坐标（选做） ===")
    result = await client.call_tool("maps_search_detail", {"id": "B0I1443ZKE"})
    data = _describe_result(result)
    if not isinstance(data, dict):
        print("没解析到 dict，跳过字段提取。")
        return

    def find(key: str) -> Any:
        """字段可能直接在最外层，也可能包在某层 dict 里，做一层简单查找。"""
        if key in data:
            return data[key]
        for value in data.values():
            if isinstance(value, dict) and key in value:
                return value[key]
        return None

    for key in ("name", "rating", "cost", "open_time", "opentime2", "location"):
        print(f"{key}: {find(key)!r}")


async def main() -> None:
    url = _build_url()
    try:
        async with Client(url, read_timeout_seconds=20) as client:
            await section_a(client)
            await section_b(client)
            print("\n=== C. 故意调错两次：看抛异常还是 is_error ===")
            await call_expecting_error(client, "C1 缺必填参数", "maps_text_search", {})
            await call_expecting_error(client, "C2 不存在的工具", "no_such_tool", {})
            await section_d(client)
    except SystemExit:
        raise
    except Exception as exc:
        print("\n连接或协议层出错（不是工具业务错误）")
        print("异常类名:", type(exc).__name__)
        print("异常信息[:400]:", _mask(exc)[:400])
        raise SystemExit(1) from None


if __name__ == "__main__":
    anyio.run(main)

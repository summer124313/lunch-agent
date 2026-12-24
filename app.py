"""Streamlit 界面：午餐推荐助手。"""

import base64
import html
import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path

import streamlit as st
from dotenv import load_dotenv

import access

# set_page_config 必须是第一条 Streamlit 命令（早于访问 st.secrets）
st.set_page_config(
    page_title="午餐推荐助手",
    page_icon="🍜",
    layout="centered",
)

# 本地读 .env；Streamlit 社区云读 st.secrets。必须先同步到环境变量再导入
# agent/tools，因为这两个模块在导入时就读取 key。
load_dotenv(Path(__file__).with_name(".env"))
try:
    # load_if_toml_exists 在本地没有 secrets.toml 时静默返回 False，不会在页面报错
    if st.secrets.load_if_toml_exists():
        access.sync_secrets_to_env(st.secrets)
except Exception:
    pass

from agent import (
    AgentError,
    call_mimo,
    refresh_config as refresh_agent_config,
    run_agent,
    summarize_trace,
)
from tools import refresh_config as refresh_search_config
from mcp_client import MCPToolbox

# 每次 rerun 都按最新环境变量刷新模块里的配置：Streamlit 在后台改完 Secrets
# 后页面会重跑，但已导入的 agent/tools 不会重新加载；不刷新就会一直用旧 key，
# 表现为提问瞬间失败（0 ms），需要手动 Reboot 应用才恢复。
refresh_agent_config()
refresh_search_config()

logger = logging.getLogger(__name__)

MAX_PROMPT_CHARS = 200  # 单次问题最长字数，太长容易让模型抓不住重点
SAMPLE_PROMPTS = [
    ("50 元 · 不吃辣 · 堂食", "附近 50 块以内，不吃辣，想吃饭"),
    ("30 元 · 面馆 · 不要香菜", "附近 30 元左右的面馆，不要香菜"),
    ("40 元 · 外卖 · 清淡", "帮我推荐外卖，预算 40，清淡一点"),
]
BANNERS_DIR = Path(__file__).with_name("assets") / "banners"
CITY_BANNERS = {
    "北京": "beijing",
    "beijing": "beijing",
    "上海": "shanghai",
    "shanghai": "shanghai",
    "深圳": "shenzhen",
    "shenzhen": "shenzhen",
    "成都": "chengdu",
    "chengdu": "chengdu",
    "广州": "guangzhou",
    "guangzhou": "guangzhou",
    "杭州": "hangzhou",
    "hangzhou": "hangzhou",
    "南京": "nanjing",
    "nanjing": "nanjing",
    "武汉": "wuhan",
    "wuhan": "wuhan",
}

_CSS = """
<style>
.lunch-hero { position: relative; height: 270px; border-radius: 20px; background-size: cover;
    background-position: center; overflow: hidden; box-shadow: 0 10px 28px rgba(150, 90, 30, 0.18);
    margin-bottom: 0.9rem; }
.lunch-hero-inner { position: absolute; inset: 0; display: flex; flex-direction: column;
    justify-content: flex-end; padding: 22px 24px;
    background: linear-gradient(180deg, rgba(22,16,10,0.02) 32%, rgba(22,16,10,0.74) 100%); }
.lunch-hero-title { color: #fff; font-size: 1.85rem; font-weight: 800; letter-spacing: .02em;
    text-shadow: 0 2px 12px rgba(0,0,0,.35); }
.lunch-hero-sub { color: rgba(255,255,255,.94); font-size: .88rem; margin-top: 4px; }
.lunch-welcome { background: linear-gradient(135deg, #fff7ea, #fffdf8); border: 1px solid #f2dcc0;
    border-radius: 16px; padding: 14px 16px; margin: 6px 0 10px 0; }
.lunch-welcome-title { font-weight: 700; color: #3b2d20; margin-bottom: 4px; }
.lunch-welcome-text { color: #6b5a49; font-size: .9rem; line-height: 1.6; }
.lunch-card { background: #fffdf8; border: 1px solid #f2dcc0; border-radius: 16px;
    padding: 14px 16px; margin: 10px 0; box-shadow: 0 3px 14px rgba(160, 100, 40, .08); }
.lunch-card-head { display: flex; align-items: center; gap: 10px; margin-bottom: 8px; flex-wrap: wrap; }
.lunch-rank { background: #e8590c; color: #fff; width: 26px; height: 26px; border-radius: 50%;
    display: inline-flex; align-items: center; justify-content: center; font-weight: 700;
    font-size: .85rem; flex: 0 0 26px; }
.lunch-name { font-weight: 800; font-size: 1.02rem; color: #2e241b; }
.lunch-badges { display: flex; gap: 8px; flex-wrap: wrap; margin: 0 0 8px 0; }
.lunch-badge { background: #fff1de; color: #8a4b12; border: 1px solid #f4d3a8; border-radius: 999px;
    padding: 2px 10px; font-size: .82rem; }
.lunch-row { display: flex; gap: 8px; padding: 3px 0; font-size: .92rem; line-height: 1.55;
    color: #3b2d20; }
.lunch-key { flex: 0 0 5.2em; color: #9a6b3c; font-weight: 600; }
.lunch-val { flex: 1; }
.lunch-extra { font-size: .88rem; color: #5b4a3a; margin-top: 4px; line-height: 1.55; }
.lunch-outro { background: #fff7ea; border-left: 4px solid #e8590c; border-radius: 8px;
    padding: 8px 12px; margin-top: 4px; }
[data-testid="stChatMessage"] { background: #ffffff; border: 1px solid #f5e6d2; border-radius: 18px;
    padding: .8rem 1rem; margin-bottom: .55rem; box-shadow: 0 2px 12px rgba(160, 100, 40, .05); }
@media (max-width: 640px) {
    .lunch-hero { height: 200px; }
    .lunch-hero-title { font-size: 1.45rem; }
    .lunch-row { flex-direction: column; gap: 0; }
    .lunch-key { flex: none; }
}
</style>
"""

# 回答里的字段名 -> 图标（按顺序匹配，先命中先用）
_FIELD_ICONS = [
    (("人均", "价格", "预算"), "💰"),
    (("评分", "好评", "口碑", "星级"), "⭐"),
    (("主打", "招牌", "特色", "推荐菜"), "🍽"),
    (("理由", "优点", "推荐"), "👍"),
    (("缺点", "注意", "提醒", "不足"), "⚠️"),
    (("营业", "时间", "几点"), "🕒"),
    (("地址", "位置"), "📍"),
    (("距离", "步行"), "🚶"),
    (("外卖", "配送"), "🛵"),
]
_BADGE_TOKENS = ("人均", "评分", "好评", "口碑", "星级")

_CARD_HEADING_PATTERNS = [
    re.compile(r"^\s*(?:#{1,4}\s*)?\*\*\s*([0-9]+)[.、．)]\s*(.+?)\s*\*\*\s*$"),
    re.compile(r"^\s*(?:#{1,4}\s*)?([0-9]+)[.、．)]\s*\*\*(.+?)\*\*\s*$"),
    re.compile(r"^\s*#{2,4}\s*([0-9]+)[.、．)]\s*(.+?)\s*$"),
]
_FIELD_PATTERN = re.compile(
    r"^\s*[-*•]\s*(?:\*\*)?([^：:*]{1,10}?)(?:\*\*)?\s*[：:]\s*(.+?)\s*$"
)


def _search_queries(trace: list[dict]) -> list[str]:
    """从 trace 里取出成功的查询摘要（web_search 搜索词或地图工具摘要），按出现顺序去重。"""
    queries: list[str] = []
    for item in trace or []:
        if not isinstance(item, dict) or item.get("type") != "tool" or not item.get("ok"):
            continue
        query = str(item.get("query") or "").strip()
        if query and query not in queries:
            queries.append(query)
    return queries


def _build_toolbox():
    """每轮问答现建地图工具箱（构造时不发网络请求）。

    构造失败（配置缺失等）就返回 None，本轮退化为纯 web_search，页面不受影响。
    """
    try:
        return MCPToolbox()
    except Exception:
        logger.exception("创建地图工具箱失败，本轮只用 web_search")
        return None


def _debug_enabled() -> bool:
    """调试工具默认隐藏；只有本地显式设置 AGENT_DEBUG_UI=1 才显示（公网部署不要设）。"""
    return access.debug_ui_enabled()


def _preference_prompt(budget: int, taboo: str) -> str:
    """把侧边栏里的预算/忌口拼成一句可以直接问的问题；都没填返回空字符串。"""
    parts: list[str] = []
    try:
        budget_value = int(budget or 0)
    except (TypeError, ValueError):
        budget_value = 0
    if budget_value > 0:
        parts.append(f"预算 {budget_value} 元以内")
    taboo_text = str(taboo or "").strip()
    if taboo_text:
        parts.append(taboo_text)
    if not parts:
        return ""
    return "帮我推荐午饭：" + "，".join(parts) + "。"


def _city_banner_slug(city: str) -> str:
    clean = str(city or "").strip().lower()
    for key, slug in CITY_BANNERS.items():
        if key in clean:
            return slug
    return "default"


def _city_banner_uri(city: str) -> str:
    """按城市返回横幅图的 data URI；找不到对应城市或图片就用默认图。"""
    slug = _city_banner_slug(city)
    path = BANNERS_DIR / f"{slug}.jpg"
    if not path.exists():
        path = BANNERS_DIR / "default.jpg"
    if not path.exists():
        return ""
    return "data:image/jpeg;base64," + base64.b64encode(path.read_bytes()).decode("ascii")


def _render_hero(location: str, city: str) -> None:
    banner = _city_banner_uri(city)
    location_text = html.escape(location or "未填写")
    if banner:
        style = f"background-image: url('{banner}');"
    else:
        style = "background: linear-gradient(135deg, #f6b26b, #e8590c);"
    st.markdown(
        f'<div class="lunch-hero" style="{style}">'
        '<div class="lunch-hero-inner">'
        '<div class="lunch-hero-title">🍜 午餐推荐助手</div>'
        f'<div class="lunch-hero-sub">当前位置：{location_text}｜推荐结果请以店铺实际信息为准</div>'
        "</div></div>",
        unsafe_allow_html=True,
    )


def _field_icon(key: str) -> str:
    for tokens, icon in _FIELD_ICONS:
        if any(token in key for token in tokens):
            return icon
    return "•"


def _is_badge_key(key: str) -> bool:
    return any(token in key for token in _BADGE_TOKENS)


def _clean_value(value: str) -> str:
    return html.escape(str(value or "").replace("**", "").replace("\n", " ").strip())


def _match_heading(line: str):
    for pattern in _CARD_HEADING_PATTERNS:
        matched = pattern.match(line)
        if matched:
            return matched
    return None


def _match_field(line: str):
    matched = _FIELD_PATTERN.match(line)
    if not matched:
        return None
    key = matched.group(1).strip()
    if "最推荐" in key:
        return None
    return matched


def _parse_recommendation(answer: str) -> dict | None:
    """把“1. 店名 + 人均/主打/理由/缺点”格式的回答拆成结构化卡片数据。

    格式不符合预期时返回 None，调用方会退回原来的纯 markdown 渲染，不会丢内容。
    """
    lines = (answer or "").splitlines()
    headings = []
    for line_no, line in enumerate(lines):
        matched = _match_heading(line)
        if matched:
            headings.append((line_no, matched))
    if len(headings) < 2:
        return None

    intro = "\n".join(lines[: headings[0][0]]).strip()
    blocks = []
    outro_lines: list[str] = []
    for position, (line_no, matched) in enumerate(headings):
        end = headings[position + 1][0] if position + 1 < len(headings) else len(lines)
        fields: list[tuple[str, str]] = []
        extras: list[str] = []
        in_outro = False
        for line in lines[line_no + 1 : end]:
            if not line.strip():
                continue
            field = _match_field(line)
            if field and not in_outro:
                fields.append((field.group(1).strip(), field.group(2).strip()))
                continue
            stripped = line.lstrip()
            is_bullet = stripped.startswith(("-", "•")) or (
                stripped.startswith("*") and not stripped.startswith("**")
            )
            if is_bullet:
                if not in_outro:
                    extras.append(line.strip())
                continue
            if position == len(headings) - 1 and fields:
                in_outro = True
                outro_lines.append(line)
            else:
                extras.append(line.strip())
        blocks.append(
            {
                "num": matched.group(1),
                "title": matched.group(2).strip().replace("**", ""),
                "fields": fields,
                "extras": extras,
            }
        )
    if sum(1 for block in blocks if block["fields"]) < 2:
        return None
    return {"intro": intro, "blocks": blocks, "outro": "\n".join(outro_lines).strip()}


def _render_recommendation_card(block: dict) -> None:
    title = _clean_value(block["title"])
    badges = []
    rows = []
    for key, value in block["fields"]:
        icon = _field_icon(key)
        if _is_badge_key(key):
            badges.append(
                f'<span class="lunch-badge">{icon} {_clean_value(key)}：{_clean_value(value)}</span>'
            )
        else:
            rows.append(
                f'<div class="lunch-row"><span class="lunch-key">{icon} {_clean_value(key)}</span>'
                f'<span class="lunch-val">{_clean_value(value)}</span></div>'
            )
    extras = "".join(
        f'<div class="lunch-extra">{_clean_value(item)}</div>' for item in block.get("extras", [])
    )
    badge_html = f'<div class="lunch-badges">{"".join(badges)}</div>' if badges else ""
    st.markdown(
        f'<div class="lunch-card">'
        f'<div class="lunch-card-head"><span class="lunch-rank">{html.escape(block["num"])}</span>'
        f'<span class="lunch-name">{title}</span></div>'
        f"{badge_html}{''.join(rows)}{extras}</div>",
        unsafe_allow_html=True,
    )


def _inline_markdown_html(text: str) -> str:
    """把 **加粗** 转成 <strong>，用于必须放在自定义 HTML 里的文本（先转义防注入）。"""
    escaped = html.escape(text or "")
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
    return escaped.replace("\n", "<br>")


def _render_answer(answer: str) -> None:
    """回答优先按推荐卡片渲染；解析不了就原样用 markdown 显示。"""
    parsed = _parse_recommendation(answer)
    if not parsed:
        st.markdown(answer)
        return
    if parsed["intro"]:
        st.markdown(parsed["intro"])
    for block in parsed["blocks"]:
        _render_recommendation_card(block)
    if parsed["outro"]:
        st.markdown(
            f'<div class="lunch-outro">{_inline_markdown_html(parsed["outro"])}</div>',
            unsafe_allow_html=True,
        )


# 这些错误码表示“工具没被执行”（参数错、预算拦截、未知工具等），界面显示「未执行」；
# 其余的失败（mcp_is_error / mcp_unavailable / search_unavailable）是“执行了但失败”，
# 要连同返回文本一起显示，方便排查是参数问题还是服务问题。
_BLOCKED_TOOL_ERRORS = {
    "invalid_arguments",
    "unknown_tool",
    "empty_query",
    "duplicate_query",
    "step_search_limit",
    "total_search_limit",
    "mcp_step_limit",
    "mcp_total_limit",
}


def _render_trace(trace: list[dict]) -> None:
    """渲染“查看运行轨迹”折叠区，可导出 JSON。"""
    summary = summarize_trace(trace)
    with st.expander(
        f"查看运行轨迹（{summary['llm_calls']} 次模型 · "
        f"{summary['searches']} 次搜索 · {summary['mcp_calls']} 次地图 · "
        f"{summary['duration_ms']} ms）"
    ):
        for index, item in enumerate(trace, start=1):
            if item["type"] == "llm":
                reason = item.get("finish_reason") or "-"
                tokens = (item.get("usage") or {}).get("total_tokens", 0)
                status = "成功" if item["ok"] else f"失败（{item['error']}）"
                st.markdown(
                    f"**{index}. 调模型** · {item['duration_ms']} ms · "
                    f"finish_reason=`{reason}` · tokens={tokens} · {status}"
                )
            else:
                title = f"**{index}. 工具 `{item['name']}`** · {item['duration_ms']} ms"
                query = str(item.get("query") or "").strip()
                query_part = f" · 查询：`{query}`" if query else ""
                if item["ok"]:
                    st.markdown(f"{title}{query_part}")
                    st.text(str(item.get("result") or "")[:800])
                elif item.get("error") in _BLOCKED_TOOL_ERRORS:
                    st.markdown(f"{title} · 未执行（`{item['error']}`）")
                else:
                    st.markdown(f"{title} · 执行失败（`{item['error']}`）{query_part}")
                    st.text(str(item.get("result") or "")[:800])
        st.download_button(
            "导出轨迹 JSON",
            data=json.dumps(trace, ensure_ascii=False, indent=2),
            file_name="trace.json",
            mime="application/json",
        )


def _conversation_markdown(messages: list[dict], location: str) -> str:
    lines = ["# 午餐推荐助手 · 对话记录", f"位置：{location or '未填写'}", ""]
    for item in messages or []:
        role = "你" if item.get("role") == "user" else "助手"
        lines.append(f"## {role}")
        lines.append(str(item.get("content") or ""))
        lines.append("")
    return "\n".join(lines)


def _feedback_path() -> Path:
    override = os.getenv("AGENT_FEEDBACK_PATH", "").strip()
    if override:
        return Path(override)
    return Path(__file__).with_name("feedback") / "feedback.jsonl"


def _save_feedback(index: int, verdict: str, note: str) -> bool:
    messages = st.session_state.get("messages") or []
    if index < 0 or index >= len(messages):
        return False
    answer = str(messages[index].get("content") or "")
    prompt = ""
    for item in reversed(messages[:index]):
        if item.get("role") == "user":
            prompt = str(item.get("content") or "")
            break
    record = {
        "time": datetime.now().astimezone().isoformat(timespec="seconds"),
        "verdict": verdict,
        "note": str(note or "").strip()[:500],
        "city": st.session_state.get("city", ""),
        "area": st.session_state.get("area", ""),
        "prompt": prompt,
        "answer": answer,
        "searches": _search_queries(st.session_state.get("last_trace") or []),
    }
    try:
        path = _feedback_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        return True
    except OSError:
        logger.exception("保存反馈失败")
        return False


def _render_feedback(index: int) -> None:
    done = st.session_state.get("feedback_done") or {}
    if index in done:
        label = "👍 有用" if done[index] == "up" else "👎 不满意"
        st.caption(f"已收到反馈（{label}），谢谢！")
        return
    target = st.session_state.get("feedback_target")
    if target and target.get("index") == index:
        verdict = target.get("verdict", "up")
        st.text_input(
            "补充一句原因（可选）",
            key="feedback_note",
            placeholder="例如：推荐很准 / 店已经关门了 / 太贵了",
        )
        col_submit, col_cancel = st.columns(2)
        with col_submit:
            if st.button("提交反馈", key="feedback_submit", use_container_width=True):
                note = st.session_state.get("feedback_note", "")
                if _save_feedback(index, verdict, note):
                    st.session_state.feedback_done = {**done, index: verdict}
                    st.session_state.feedback_target = None
                    st.rerun()
                else:
                    st.warning("反馈没保存成功，请稍后再试。")
        with col_cancel:
            if st.button("取消", key="feedback_cancel", use_container_width=True):
                st.session_state.feedback_target = None
                st.rerun()
        return
    col_up, col_down, _spacer = st.columns([1, 1, 3])
    with col_up:
        if st.button("👍 有用", key="feedback_up", use_container_width=True):
            st.session_state.feedback_target = {"index": index, "verdict": "up"}
            st.session_state.feedback_note = ""
            st.rerun()
    with col_down:
        if st.button("👎 不满意", key="feedback_down", use_container_width=True):
            st.session_state.feedback_target = {"index": index, "verdict": "down"}
            st.session_state.feedback_note = ""
            st.rerun()


def _render_answer_actions(index: int) -> None:
    col_regen, _spacer = st.columns([1, 3])
    with col_regen:
        if st.button("重新生成回答", key="regenerate_turn", use_container_width=True):
            st.session_state.pending_regenerate = True
            st.rerun()
    _render_feedback(index)


def _handle_login() -> None:
    expected = os.getenv("APP_PASSWORD", "").strip()
    entered = str(st.session_state.get("auth_password") or "")
    if access.check_password(expected, entered):
        st.session_state.authed = True
        st.session_state.auth_error = ""
        st.session_state.auth_password = ""
    else:
        st.session_state.auth_error = "密码不对，请再试一次。"


def _render_login_gate() -> None:
    _left, center, _right = st.columns([1, 2, 1])
    with center:
        st.title("🍜 午餐推荐助手")
        st.caption("内部体验页面，请输入访问密码。")
        st.text_input(
            "访问密码",
            type="password",
            key="auth_password",
            on_change=_handle_login,
            placeholder="请输入访问密码",
        )
        st.button(
            "进入",
            key="auth_submit",
            on_click=_handle_login,
            type="primary",
            use_container_width=True,
        )
        if st.session_state.get("auth_error"):
            st.error(str(st.session_state.auth_error))


def _render_quota(slot) -> None:
    limits = access.get_limits()
    session_used = int(st.session_state.get("quota_session_used", 0))
    daily_used = access.read_daily_usage()
    slot.caption(
        f"额度：本会话剩余 {max(0, limits['session'] - session_used)} 次 · "
        f"今日全站剩余 {max(0, limits['daily'] - daily_used)} 次"
    )


def _reset_chat() -> None:
    st.session_state.messages = []
    st.session_state.pending_prompt = ""
    st.session_state.pending_retry = False
    st.session_state.pending_regenerate = False
    st.session_state.last_failure = None
    st.session_state.last_trace = []
    st.session_state.feedback_target = None
    st.session_state.feedback_done = {}
    st.session_state.location_notice = ""


if "messages" not in st.session_state:
    st.session_state.messages = []
if "city" not in st.session_state:
    st.session_state.city = "北京"
if "area" not in st.session_state:
    st.session_state.area = ""
if "pending_prompt" not in st.session_state:
    st.session_state.pending_prompt = ""
if "pending_retry" not in st.session_state:
    st.session_state.pending_retry = False
if "pending_regenerate" not in st.session_state:
    st.session_state.pending_regenerate = False
if "last_failure" not in st.session_state:
    st.session_state.last_failure = None
if "last_trace" not in st.session_state:
    st.session_state.last_trace = []
if "feedback_target" not in st.session_state:
    st.session_state.feedback_target = None
if "feedback_done" not in st.session_state:
    st.session_state.feedback_done = {}
if "location_notice" not in st.session_state:
    st.session_state.location_notice = ""
if "authed" not in st.session_state:
    st.session_state.authed = False
if "auth_error" not in st.session_state:
    st.session_state.auth_error = ""
if "quota_session_used" not in st.session_state:
    st.session_state.quota_session_used = 0

# 登录门禁：必须配置 APP_PASSWORD，输对密码才能看到主界面
expected_password = os.getenv("APP_PASSWORD", "").strip()
if not expected_password:
    st.error(
        "服务还没有配置访问密码（APP_PASSWORD）。"
        "请在 .env 或部署平台的 Secrets 里设置后重启。"
    )
    st.stop()
if not st.session_state.get("authed"):
    _render_login_gate()
    st.stop()
missing_config = access.missing_required_config()
if missing_config:
    st.error(
        "服务还没有配置好：缺少 " + "、".join(missing_config) + "。"
        "请在 .env 或部署平台的 Secrets 里填写后重启。"
    )
    st.stop()

with st.sidebar:
    st.header("📍 你在哪？")
    st.text_input("城市", key="city", placeholder="例如：北京")
    st.text_input("商圈 / 地标", key="area", placeholder="例如：国贸")
    st.caption("只填地名（如 国贸、春熙路）；菜系/口味请写进问题里，别填在这里。")
    city_now = str(st.session_state.get("city") or "").strip()
    area_now = str(st.session_state.get("area") or "").strip()
    if not city_now:
        st.caption("⚠️ 还没填城市，推荐可能不准确。")
    elif not area_now:
        st.caption("未填商圈：将按城市范围搜索。")
    else:
        st.caption(f"当前位置：{city_now} · {area_now}（切换位置会自动清空对话）")

    st.divider()
    st.header("🍽 我的偏好（可选）")
    st.number_input(
        "预算（元以内，0 表示不限）",
        min_value=0,
        max_value=500,
        step=5,
        key="pref_budget",
    )
    st.text_input(
        "忌口 / 口味",
        key="pref_taboo",
        placeholder="例如：不吃辣、不要香菜",
    )
    pref_prompt = _preference_prompt(
        st.session_state.get("pref_budget", 0),
        st.session_state.get("pref_taboo", ""),
    )
    if st.button(
        "按偏好推荐",
        key="pref_recommend",
        use_container_width=True,
        disabled=not pref_prompt,
    ):
        st.session_state.pending_prompt = pref_prompt
        st.rerun()
    if pref_prompt:
        st.caption(f"将发送：{pref_prompt}")
    else:
        st.caption("先填预算或忌口，就能一键带着偏好提问。")

    st.divider()
    location = " · ".join(part for part in [city_now, area_now] if part)
    st.download_button(
        "导出对话（Markdown）",
        data=_conversation_markdown(st.session_state.messages, location),
        file_name="lunch_chat.md",
        mime="text/markdown",
        key="export_chat",
        use_container_width=True,
        disabled=not st.session_state.messages,
    )
    if st.button("清空对话", key="clear_chat", use_container_width=True):
        _reset_chat()
        st.rerun()

    st.divider()
    quota_slot = st.empty()
    _render_quota(quota_slot)
    if st.button("退出登录", key="logout", use_container_width=True):
        st.session_state.authed = False
        st.session_state.auth_password = ""
        st.session_state.auth_error = ""
        _reset_chat()
        st.rerun()

    if _debug_enabled():
        with st.expander("调试工具"):
            if st.button("测试 MiMo 连接"):
                try:
                    with st.spinner("正在测试..."):
                        message, _meta = call_mimo(
                            [{"role": "user", "content": "请只回复四个字：连接成功"}]
                        )
                    st.success(message.get("content") or "连接成功")
                except Exception as exc:
                    logger.exception("测试 MiMo 连接失败")
                    st.error(f"连接失败（{exc.__class__.__name__}），详情见运行终端的日志。")

            if st.button("测试搜索"):
                from tools import web_search

                query = " ".join(
                    part.strip()
                    for part in [
                        st.session_state.city,
                        st.session_state.area,
                        "午饭",
                    ]
                    if part.strip()
                )
                with st.spinner("正在搜索..."):
                    result = web_search(query, count=3)
                st.text(result[:1000])

# 切换城市/商圈时自动清空对话，避免旧位置的上下文干扰
previous_location = st.session_state.get("active_location")
if previous_location is None:
    st.session_state.active_location = location
elif location != previous_location:
    st.session_state.active_location = location
    if st.session_state.messages:
        _reset_chat()
        st.session_state.location_notice = (
            f"位置已切换为「{location or '未填写'}」，已为你清空对话。"
        )

st.markdown(_CSS, unsafe_allow_html=True)
_render_hero(location, city_now)

# 本轮输入可能来自：底部输入框 / 示例或偏好按钮 / 重新生成 / 失败重试
quota_limits = access.get_limits()
quota_notice = ""
prompt = st.chat_input("例如：50 块以内，不吃辣，想吃饭", max_chars=MAX_PROMPT_CHARS)
retry_mode = False
if not prompt:
    if st.session_state.pending_prompt:
        prompt = st.session_state.pending_prompt
        st.session_state.pending_prompt = ""
    elif st.session_state.pending_regenerate:
        st.session_state.pending_regenerate = False
        messages = st.session_state.messages
        regenerate_reason = access.quota_block_reason(
            st.session_state.get("quota_session_used", 0),
            access.read_daily_usage(),
            quota_limits,
        )
        if regenerate_reason:
            quota_notice = access.quota_message(regenerate_reason, quota_limits)
        elif (
            len(messages) >= 2
            and messages[-1].get("role") == "assistant"
            and messages[-2].get("role") == "user"
        ):
            prompt = str(messages[-2].get("content") or "")
            # 去掉旧回答，按同一个问题重新跑一遍
            st.session_state.messages = messages[:-1]
            st.session_state.feedback_target = None
            st.session_state.feedback_done = {}
            retry_mode = True
    elif st.session_state.pending_retry:
        st.session_state.pending_retry = False
        last_user = next(
            (
                item
                for item in reversed(st.session_state.messages)
                if item.get("role") == "user"
            ),
            None,
        )
        if last_user:
            prompt = str(last_user.get("content") or "")
            retry_mode = True

input_error = ""
raw_prompt = prompt
prompt = (prompt or "").strip()
if len(prompt) > MAX_PROMPT_CHARS:
    input_error = (
        f"问题有点长（{len(prompt)} 字，最多 {MAX_PROMPT_CHARS} 字），请精简一下再发。"
    )
    prompt = ""
elif raw_prompt and not prompt:
    input_error = "请输入具体需求，例如预算、口味或想吃的类型。"

# 调用额度护栏：先检查、再计数，超限时直接拦下，不发请求也不把消息写进历史
if prompt:
    block_reason = access.quota_block_reason(
        st.session_state.get("quota_session_used", 0),
        access.read_daily_usage(),
        quota_limits,
    )
    if block_reason:
        quota_notice = access.quota_message(block_reason, quota_limits)
        prompt = ""
    else:
        st.session_state.quota_session_used = (
            int(st.session_state.get("quota_session_used", 0)) + 1
        )
        access.increment_daily_usage()
        _render_quota(quota_slot)

# 重新生成/重试时用户消息已经在历史里，不重复追加也不重复显示
if prompt and not retry_mode:
    st.session_state.messages.append({"role": "user", "content": prompt})
    st.session_state.feedback_target = None

last_index = len(st.session_state.messages) - 1
for index, message in enumerate(st.session_state.messages):
    if message["role"] in ("user", "assistant"):
        avatar = "🧑" if message["role"] == "user" else "🍜"
        with st.chat_message(message["role"], avatar=avatar):
            if message["role"] == "assistant":
                _render_answer(message["content"])
                if index == last_index:
                    _render_answer_actions(index)
            else:
                st.markdown(message["content"])

if not st.session_state.messages:
    st.markdown(
        '<div class="lunch-welcome">'
        '<div class="lunch-welcome-title">👋 还没开始？直接点一个示例</div>'
        '<div class="lunch-welcome-text">先在左侧填好「城市」和「商圈 / 地标」，再在底部输入预算、口味和忌口；'
        "也可以点下面的示例直接开始：</div></div>",
        unsafe_allow_html=True,
    )
    sample_cols = st.columns(len(SAMPLE_PROMPTS))
    for index, (label, text) in enumerate(SAMPLE_PROMPTS):
        with sample_cols[index]:
            if st.button(label, key=f"sample_{index}", use_container_width=True):
                st.session_state.pending_prompt = text
                st.rerun()
            st.caption(text)

if st.session_state.get("location_notice"):
    st.info(st.session_state.location_notice)
    st.session_state.location_notice = ""

if input_error:
    st.warning(input_error)
if quota_notice:
    st.warning(quota_notice)

if prompt:
    # 新一轮或重试开始前，先清掉上一轮的失败提示
    st.session_state.last_failure = None
    answer = ""
    trace = []
    failed = False
    failure_kind = "error"
    failure_message = ""
    try:
        with st.spinner("正在搜索并整理，通常需要 10–30 秒..."):
            answer, trace = run_agent(
                st.session_state.messages,
                city=st.session_state.city,
                area=st.session_state.area,
                toolbox=_build_toolbox(),
            )
        if not answer:
            failed = True
            failure_kind = "warning"
            failure_message = "这次没有拿到回答，请再试一次。"
    except AgentError as exc:
        failed = True
        trace = exc.trace
        failure_message = exc.user_message
    except Exception:
        failed = True
        # 原始异常只写进服务端日志（运行 streamlit 的终端），不给用户看上游原文
        logger.exception("运行 Agent 时出现未预期的错误")
        failure_message = "调用失败：服务暂时不可用，请稍后再试。"

    if failed:
        st.session_state.last_trace = trace
        st.session_state.last_failure = {
            "kind": failure_kind,
            "message": failure_message,
            "trace": trace,
        }
    else:
        st.session_state.messages.append({"role": "assistant", "content": answer})
        st.session_state.last_trace = trace
        assistant_index = len(st.session_state.messages) - 1
        with st.chat_message("assistant", avatar="🍜"):
            _render_answer(answer)
            if trace:
                queries = _search_queries(trace)
                if queries:
                    st.caption("🔎 本次查询：" + " ｜ ".join(f"`{query}`" for query in queries))
                else:
                    st.caption("🔎 本次回答没有调用搜索或地图工具（基于已有对话）。")
                _render_trace(trace)
            _render_answer_actions(assistant_index)

# 失败提示保存在 session_state 里：rerun 后“重试这条”按钮仍在，
# 否则按钮只在失败那一次渲染，点击状态会丢失。
failure = st.session_state.last_failure
if failure:
    if failure.get("kind") == "warning":
        st.warning(str(failure.get("message") or "这次没有拿到回答，请再试一次。"))
    else:
        st.error(str(failure.get("message") or "调用失败：服务暂时不可用，请稍后再试。"))
    if st.button("重试这条", key="retry_turn"):
        st.session_state.pending_retry = True
        st.session_state.last_failure = None
        st.rerun()
    failure_trace = failure.get("trace") or []
    if failure_trace:
        _render_trace(failure_trace)

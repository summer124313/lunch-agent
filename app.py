"""Streamlit 界面：午餐推荐助手。"""

import json
import logging

import streamlit as st

from agent import AgentError, call_mimo, run_agent, summarize_trace

logger = logging.getLogger(__name__)

MAX_PROMPT_CHARS = 200  # 单次问题最长字数，太长容易让模型抓不住重点
SAMPLE_PROMPTS = [
    ("国贸 50 元 · 不吃辣", "国贸附近 50 块以内，不吃辣，想吃饭"),
    ("30 元面馆 · 不要香菜", "附近 30 元左右的面馆，不要香菜"),
    ("外卖 40 元 · 清淡", "帮我推荐外卖，预算 40，清淡一点"),
]


def _search_queries(trace: list[dict]) -> list[str]:
    """从 trace 里取出成功的搜索词，按出现顺序去重。"""
    queries: list[str] = []
    for item in trace or []:
        if not isinstance(item, dict) or item.get("type") != "tool" or not item.get("ok"):
            continue
        query = str(item.get("query") or "").strip()
        if query and query not in queries:
            queries.append(query)
    return queries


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


def _render_trace(trace: list[dict]) -> None:
    """渲染“查看运行轨迹”折叠区，可导出 JSON。"""
    summary = summarize_trace(trace)
    with st.expander(
        f"查看运行轨迹（{summary['llm_calls']} 次模型 · "
        f"{summary['searches']} 次搜索 · {summary['duration_ms']} ms）"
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
                if item["ok"]:
                    st.markdown(f"{title} · 搜索词：`{item.get('query', '')}`")
                    st.text(item["result"][:800])
                else:
                    st.markdown(f"{title} · 未执行（`{item['error']}`）")
        st.download_button(
            "导出轨迹 JSON",
            data=json.dumps(trace, ensure_ascii=False, indent=2),
            file_name="trace.json",
            mime="application/json",
        )


st.set_page_config(
    page_title="午餐推荐助手",
    page_icon="🍜",
    layout="centered",
)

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

with st.sidebar:
    st.header("📍 你在哪？")
    st.text_input("城市", key="city", placeholder="例如：北京")
    st.text_input("商圈 / 地标", key="area", placeholder="例如：国贸")
    st.caption("第一版手动填写；以后再加“使用我的位置”。")
    st.caption("切换城市后，建议清空对话，避免旧位置干扰。")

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
    if st.button("清空对话", key="clear_chat", use_container_width=True):
        st.session_state.messages = []
        st.session_state.pending_prompt = ""
        st.session_state.pending_retry = False
        st.session_state.pending_regenerate = False
        st.session_state.last_failure = None
        st.rerun()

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

location = " ".join(
    part.strip()
    for part in [st.session_state.city, st.session_state.area]
    if part.strip()
)
st.title("🍜 午餐推荐助手")
st.caption(f"当前位置：{location or '未填写'}｜推荐结果请以店铺实际信息为准")

# 本轮输入可能来自：底部输入框 / 示例或偏好按钮 / 重新生成 / 失败重试
prompt = st.chat_input("例如：50 块以内，不吃辣，想吃饭")
retry_mode = False
if not prompt:
    if st.session_state.pending_prompt:
        prompt = st.session_state.pending_prompt
        st.session_state.pending_prompt = ""
    elif st.session_state.pending_regenerate:
        st.session_state.pending_regenerate = False
        messages = st.session_state.messages
        if (
            len(messages) >= 2
            and messages[-1].get("role") == "assistant"
            and messages[-2].get("role") == "user"
        ):
            prompt = str(messages[-2].get("content") or "")
            # 去掉旧回答，按同一个问题重新跑一遍
            st.session_state.messages = messages[:-1]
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

# 重新生成/重试时用户消息已经在历史里，不重复追加也不重复显示
if prompt and not retry_mode:
    st.session_state.messages.append({"role": "user", "content": prompt})

last_index = len(st.session_state.messages) - 1
for index, message in enumerate(st.session_state.messages):
    if message["role"] in ("user", "assistant"):
        with st.chat_message(message["role"]):
            st.markdown(message["content"])
            if message["role"] == "assistant" and index == last_index:
                if st.button("重新生成回答", key="regenerate_turn"):
                    st.session_state.pending_regenerate = True
                    st.rerun()

if not st.session_state.messages:
    st.info(
        "先在左侧填好「城市」和「商圈 / 地标」，再在底部输入预算、口味和忌口。"
        "也可以点一个示例直接开始："
    )
    sample_cols = st.columns(len(SAMPLE_PROMPTS))
    for index, (label, text) in enumerate(SAMPLE_PROMPTS):
        with sample_cols[index]:
            if st.button(label, key=f"sample_{index}", use_container_width=True):
                st.session_state.pending_prompt = text
                st.rerun()
            st.caption(text)

if input_error:
    st.warning(input_error)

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
        st.session_state.last_failure = {
            "kind": failure_kind,
            "message": failure_message,
            "trace": trace,
        }
    else:
        with st.chat_message("assistant"):
            st.markdown(answer)
            if trace:
                queries = _search_queries(trace)
                if queries:
                    st.caption("🔎 本次搜索：" + " ｜ ".join(f"`{query}`" for query in queries))
                else:
                    st.caption("🔎 本次回答没有调用搜索（基于已有对话）。")
                _render_trace(trace)
            if st.button("重新生成回答", key="regenerate_turn"):
                st.session_state.pending_regenerate = True
                st.rerun()
        st.session_state.messages.append({"role": "assistant", "content": answer})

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

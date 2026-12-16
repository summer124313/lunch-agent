"""Streamlit 界面：午餐推荐助手。"""

import json
import logging

import streamlit as st

from agent import AgentError, call_mimo, run_agent, summarize_trace

logger = logging.getLogger(__name__)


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

with st.sidebar:
    st.header("📍 你在哪？")
    st.text_input("城市", key="city", placeholder="例如：北京")
    st.text_input("商圈 / 地标", key="area", placeholder="例如：国贸")
    st.caption("第一版手动填写；以后再加“使用我的位置”。")
    st.caption("切换城市后，建议清空对话，避免旧位置干扰。")

    if st.button("清空对话", use_container_width=True):
        st.session_state.messages = []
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

for message in st.session_state.messages:
    if message["role"] in ("user", "assistant"):
        with st.chat_message(message["role"]):
            st.markdown(message["content"])

prompt = st.chat_input("例如：50 块以内，不吃辣，想吃饭")
if prompt:
    st.session_state.messages.append({"role": "user", "content": prompt})
    with st.chat_message("user"):
        st.markdown(prompt)

    with st.chat_message("assistant"):
        answer = ""
        trace = []
        try:
            with st.spinner("正在搜索并整理..."):
                answer, trace = run_agent(
                    st.session_state.messages,
                    city=st.session_state.city,
                    area=st.session_state.area,
                )
            if not answer:
                answer = "这次没有拿到回答，请再试一次。"
            st.markdown(answer)
        except AgentError as exc:
            trace = exc.trace
            st.error(exc.user_message)
        except Exception:
            # 原始异常只写进服务端日志（运行 streamlit 的终端），不给用户看上游原文
            logger.exception("运行 Agent 时出现未预期的错误")
            st.error("调用失败：服务暂时不可用，请稍后再试。")

        if trace:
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

    if answer:
        st.session_state.messages.append({"role": "assistant", "content": answer})
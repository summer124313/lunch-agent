"""访问控制与调用额度：密码校验、每日/每会话额度、secrets 桥接。

这里只放纯逻辑（不依赖 Streamlit），方便离线测试；页面展示在 app.py。

注意：阶段 6.1 起，页面读写反馈/每日额度走 `storage.py`（存储 MCP + SQLite）。
本文件里的 `read_daily_usage` / `increment_daily_usage` 是旧的 JSON 文件实现，
保留用于兼容旧数据（storage_store 迁移时会读同样的文件路径）和纯函数测试。
"""

import hmac
import json
import os
from datetime import datetime
from pathlib import Path

DEFAULT_SESSION_LIMIT = 10  # 每个浏览器会话最多真实调用几次 Agent
DEFAULT_DAILY_LIMIT = 100  # 全站每天最多真实调用几次 Agent

# 部署到 Streamlit 社区云时，这些值放在 st.secrets 里；启动时同步到环境变量
SECRET_KEYS = (
    "MIMO_API_KEY",
    "MIMO_BASE_URL",
    "MIMO_MODEL",
    "DEEPSEEK_API_KEY",
    "DEEPSEEK_SEARCH_URL",
    "APP_PASSWORD",
    "AGENT_SESSION_LIMIT",
    "AGENT_DAILY_LIMIT",
    "AGENT_USAGE_PATH",
    "AGENT_FEEDBACK_PATH",
    "AGENT_STORAGE_DB",
    "AGENT_STORAGE_MCP",
    "AGENT_STORAGE_MCP_URL",
    "AGENT_DEBUG_UI",
)
REQUIRED_ENV_KEYS = ("MIMO_API_KEY", "DEEPSEEK_API_KEY")


def sync_secrets_to_env(secrets, environ=None) -> list[str]:
    """把 st.secrets 里的配置补进环境变量；已有环境变量（如本地 .env）优先，不覆盖。"""
    env = os.environ if environ is None else environ
    applied: list[str] = []
    for key in SECRET_KEYS:
        if str(env.get(key, "") or "").strip():
            continue
        try:
            value = secrets[key]
        except Exception:
            continue
        text = str(value).strip() if value is not None else ""
        if text:
            env[key] = text
            applied.append(key)
    return applied


def missing_required_config(environ=None) -> list[str]:
    """返回还缺哪些必需配置（key 为空或仍是 your_ 占位符）。"""
    env = os.environ if environ is None else environ
    missing: list[str] = []
    for key in REQUIRED_ENV_KEYS:
        value = str(env.get(key, "") or "").strip()
        if not value or value.startswith("your_"):
            missing.append(key)
    return missing


def check_password(expected: str, entered: str) -> bool:
    """常量时间比较密码；没有配置密码时一律拒绝。"""
    expected_text = str(expected or "")
    if not expected_text:
        return False
    entered_text = str(entered or "")
    return hmac.compare_digest(
        expected_text.encode("utf-8"), entered_text.encode("utf-8")
    )


def _positive_int(value, default: int) -> int:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def get_limits(environ=None) -> dict:
    """读取额度配置，非法值退回默认值。"""
    env = os.environ if environ is None else environ
    return {
        "session": _positive_int(
            env.get("AGENT_SESSION_LIMIT"), DEFAULT_SESSION_LIMIT
        ),
        "daily": _positive_int(env.get("AGENT_DAILY_LIMIT"), DEFAULT_DAILY_LIMIT),
    }


def debug_ui_enabled(environ=None) -> bool:
    """调试工具只认环境变量 AGENT_DEBUG_UI=1；公网部署不要设置。"""
    env = os.environ if environ is None else environ
    return str(env.get("AGENT_DEBUG_UI", "") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def usage_file_path(environ=None) -> Path:
    env = os.environ if environ is None else environ
    override = str(env.get("AGENT_USAGE_PATH", "") or "").strip()
    if override:
        return Path(override)
    return Path(__file__).with_name("feedback") / "usage.json"


def _day(today=None) -> str:
    return today or datetime.now().strftime("%Y-%m-%d")


def read_daily_usage(path=None, today=None, environ=None) -> int:
    """读取今天已用次数；文件不存在、损坏或不是今天的记录都按 0 算。"""
    file = Path(path) if path else usage_file_path(environ)
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    if not isinstance(data, dict) or data.get("date") != _day(today):
        return 0
    try:
        return max(0, int(data.get("count", 0)))
    except (TypeError, ValueError):
        return 0


def increment_daily_usage(path=None, today=None, environ=None) -> tuple[bool, int]:
    """今天已用次数 +1，写入 JSON 文件；写失败返回 (False, 计算出的新值)。"""
    file = Path(path) if path else usage_file_path(environ)
    day = _day(today)
    count = read_daily_usage(file, day) + 1
    try:
        file.parent.mkdir(parents=True, exist_ok=True)
        temp = file.with_name(file.name + ".tmp")
        temp.write_text(
            json.dumps({"date": day, "count": count}, ensure_ascii=False),
            encoding="utf-8",
        )
        temp.replace(file)
    except OSError:
        return False, count
    return True, count


def quota_block_reason(session_used: int, daily_used: int, limits: dict) -> str:
    """还能提问返回空字符串；否则返回 'daily'（当天用完）或 'session'（本会话用完）。"""
    if int(daily_used or 0) >= int(limits.get("daily", DEFAULT_DAILY_LIMIT)):
        return "daily"
    if int(session_used or 0) >= int(limits.get("session", DEFAULT_SESSION_LIMIT)):
        return "session"
    return ""


def quota_message(reason: str, limits: dict) -> str:
    if reason == "daily":
        return (
            f"今天的体验次数已用完（每天最多 {limits.get('daily')} 次），"
            "请明天再来。"
        )
    if reason == "session":
        return (
            f"本会话的提问次数已用完（每会话最多 {limits.get('session')} 次）。"
            "可以刷新页面重新开始，或明天再来。"
        )
    return ""

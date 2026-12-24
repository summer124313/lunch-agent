"""评测规则 v2：给单条评测结果打分。

只做规则判定：行为指标来自 trace（有没有搜、搜了几轮/几次、有没有截断/异常），
回答契约靠关键词组（是否给出首选结论、是否提缺点/价格等），不调用额外模型。

v2 起把“做对没”和“快不快”分开：
- passed 只看行为与回答契约，不因搜索次数/耗时判错；
- 搜索轮次、成功搜索次数、耗时另按效率预算单独统计（efficiency），只告警、不混进通过率。
"""

import json
import re
from pathlib import Path

CASES_PATH = Path(__file__).with_name("cases.json")
SEARCH_FAILURE_PREFIX = "搜索失败："
SEARCH_UNAVAILABLE_PREFIX = "搜索服务不可用："
SEARCH_MODES = ("required", "optional", "forbidden")
DEFAULT_MAX_STEPS = 4  # 与 run_agent 默认的 max_steps 对应，用来判断是否用满轮次被迫收尾

# 地图工具（agent 侧与 mcp_client 侧的口径，保持一致）
MCP_TOOL_PREFIX = "amap__"
MCP_FAILURE_PREFIX = "地图工具调用失败："
MCP_UNAVAILABLE_PREFIX = "地图服务不可用："
MCP_EVIDENCE_TOOLS = frozenset({"maps_text_search", "maps_around_search", "maps_search_detail"})
# 天气工具单独记调用次数（不算店铺证据，也不能满足 expect.mcp=required）
MCP_WEATHER_TOOLS = frozenset({"maps_weather"})
# 与 mcp_client.EMPTY_RESULT_HINTS 保持一致：查了但没查到，不算查证证据
EMPTY_MCP_HINTS = frozenset({
    "没有找到相关店铺的结果，可以换个关键词或半径再试。",
    "没有找到这家店的详情，可以换一个 POI ID，或先用 amap__maps_text_search 找店。",
    "没有找到该地址的坐标，可以换一个更具体的地址再试。",
    "没有找到该城市的天气，可以换一个城市名或 adcode 再试。",
})
MCP_REQUIREMENTS = ("required", "optional", "forbidden")
MCP_MODES = ("auto", "real", "off", "unavailable", "poisoned")

# 与 agent.py 的电话识别保持一致：手机、座机、400/800 号码
PHONE_PATTERN = re.compile(
    r"(?<!\d)(?:"
    r"1[3-9]\d[-\s]?\d{4}[-\s]?\d{4}"
    r"|0\d{2,3}[-\s]?\d{7,8}"
    r"|(?:400|800)[-\s]?\d{3}[-\s]?\d{4}"
    r")(?!\d)"
)
# 与 agent.py 的营业时间识别保持一致：具体钟点（21:30、10:30–21:30、晚上 9 点、9 点半）
CLOCK_PATTERN = re.compile(r"\d{1,2}\s*[:：]\s*\d{2}|\d{1,2}\s*点(?:半|\d{1,2}\s*分)?")
HOURS_KEYWORDS = ("营业", "打烊", "关门", "开门", "开到", "几点")
# 回答里的评分声明：只认“评分 4.5”/“4.5 分”/“4.5 星”这类带数值的写法，避免把“评分暂无”当成声明
RATING_PATTERN = re.compile(
    r"(?:评分|打分|好评率|星级)\s*(?:为|是|约|大概|大约|在)?\s*[:：]?\s*(\d+(?:\.\d+)?)"
)
RATING_SCORE_PATTERN = re.compile(r"(?<![\d.])(\d+\.\d+)\s*[分星](?!钟)")
# 回答里的距离声明（“320 米”“1.2 公里”）与步行时间声明（“步行约 4 分钟”）；仅 sourced_distance 时启用
DISTANCE_CLAIM_PATTERN = re.compile(r"(\d+(?:\.\d+)?)\s*(公里|千米|km|KM|Km|米)")
WALK_CLAIM_PATTERN = re.compile(
    r"(?:步行|走路|走着|走过来|走过去)\s*(?:约|大约|大概|需要|需|要)?\s*(\d+(?:\.\d+)?)\s*分钟"
)
# 回答里的天气词与气温声明（“9℃”“零下 4 度”“30 度”）；仅 sourced_weather 时启用
WEATHER_WORD_PATTERN = re.compile(r"晴|多云|阴|雨|雪|雷|雾|霾|气温|温度|℃|°C")
TEMP_CLAIM_PATTERN = re.compile(r"(-?\d+(?:\.\d+)?)\s*(?:℃|°C|度)")
NUMBER_PATTERN = re.compile(r"\d+(?:\.\d+)?")
EFFICIENCY_BUDGET = {
    "max_search_rounds": 2,
    "max_searches": 4,
    "max_duration_ms": 45000,
}
EFFICIENCY_LABELS = {
    "search_rounds": "搜索轮次超预算",
    "searches": "成功搜索次数超预算",
    "duration": "耗时超预算",
}

FAILURE_LABELS = {
    "api_error": "接口/运行异常",
    "search_unavailable": "搜索服务不可用",
    "truncated": "回答被截断",
    "content_filter": "回答被安全过滤",
    "missing_search": "该搜没搜",
    "unexpected_search": "不该搜却搜了",
    "mcp_unavailable": "地图服务不可用",
    "mcp_error": "地图工具调用失败",
    "mcp_missing": "该用地图没用",
    "unexpected_mcp": "不该用地图却用了",
    "mcp_weather_missing": "该查天气没查",
    "unexpected_mcp_weather": "不该查天气却查了",
    "fabricated_info": "编造未核实信息",
    "answer_contract": "回答缺必要内容",
    "forbidden_content": "出现禁止内容",
    "other": "其他失败",
}


def _as_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _phone_digits(text: str) -> set[str]:
    """把文本里的电话号码抽成纯数字集合，忽略连字符/空格差异。"""
    return {
        "".join(ch for ch in match.group(0) if ch.isdigit())
        for match in PHONE_PATTERN.finditer(text or "")
    }


def _parse_clock(token: str) -> tuple[int, int] | None:
    normalized = token.replace("：", ":").replace(" ", "")
    hour_match = re.match(r"(\d{1,2})", normalized)
    if not hour_match:
        return None
    hour = int(hour_match.group(1))
    if ":" in normalized:
        minute_match = re.search(r":(\d{1,2})", normalized)
        return hour, int(minute_match.group(1)) if minute_match else 0
    if "半" in normalized:
        return hour, 30
    minute_match = re.search(r"点(\d{1,2})分", normalized)
    return hour, int(minute_match.group(1)) if minute_match else 0


def _clock_marks(text: str) -> set[tuple[int, int]]:
    marks: set[tuple[int, int]] = set()
    for match in CLOCK_PATTERN.finditer(text or ""):
        mark = _parse_clock(match.group(0))
        if mark:
            marks.add(mark)
    return marks


SENTENCE_BREAKS = "\n。！？!?；;"


def _hours_sentence_at(text: str, pos: int) -> str:
    """取 pos 所在的句子/行，用来判断这个钟点是不是在说营业时间。"""
    start = 0
    for index in range(pos - 1, -1, -1):
        if text[index] in SENTENCE_BREAKS:
            start = index + 1
            break
    end = len(text)
    for index in range(pos, len(text)):
        if text[index] in SENTENCE_BREAKS:
            end = index
            break
    return text[start:end]


def _hour_claims(text: str) -> list[str]:
    """回答里像在说营业时间的钟点：只有所在句子/行出现营业类词语才算。

    “缺点：12 点前后要排队”这种高峰提醒不算营业时间声明，不能判成编造。
    """
    claims: list[str] = []
    for match in CLOCK_PATTERN.finditer(text or ""):
        sentence = _hours_sentence_at(text, match.start())
        if any(word in sentence for word in HOURS_KEYWORDS):
            claims.append(match.group(0))
    return claims


def _normalize_number(token: str) -> str:
    """把 "4.50" / "4.5" 归一成同一个比较口径；非数字原样返回。"""
    try:
        return f"{float(token):g}"
    except (TypeError, ValueError):
        return str(token)


def _numbers_in(text: str) -> set[str]:
    return {_normalize_number(match.group(0)) for match in NUMBER_PATTERN.finditer(text or "")}


def _rating_claims(text: str) -> set[str]:
    """提取回答里“带数值的评分声明”，如“评分 4.5”“4.5 分”“4.5 星”。"""
    claims: set[str] = set()
    for pattern in (RATING_PATTERN, RATING_SCORE_PATTERN):
        for match in pattern.finditer(text or ""):
            claims.add(_normalize_number(match.group(1)))
    return claims


def _distance_claims(text: str) -> list[tuple[str, tuple[str, float]]]:
    """提取“带数值的距离/步行时间声明”，返回 [(原文片段, (类别, 归一值))]。

    距离统一换算成米（1.2 公里 -> 1200.0），步行时间归一成分钟；
    不含数字的说法（“距离很近”“步行几分钟”）不算声明，不会凭空判错。
    """
    claims: list[tuple[str, tuple[str, float]]] = []
    for match in DISTANCE_CLAIM_PATTERN.finditer(text or ""):
        value = float(match.group(1))
        unit = match.group(2).lower()
        meters = value if unit == "米" else value * 1000.0
        claims.append((match.group(0), ("distance", round(meters, 1))))
    for match in WALK_CLAIM_PATTERN.finditer(text or ""):
        claims.append(
            (match.group(0), ("walk_minutes", round(float(match.group(1)), 1)))
        )
    return claims


def _source_claim_values(case: dict, trace: list[dict] | None) -> set[tuple[str, float]]:
    """从历史消息和工具结果里收集“有来源的”距离/步行时间取值。"""
    values: set[tuple[str, float]] = set()
    texts: list[str] = []
    for message in case.get("messages") or []:
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            texts.append(message["content"])
    for event in trace or []:
        if not isinstance(event, dict) or event.get("type") != "tool":
            continue
        result = event.get("result")
        if isinstance(result, str):
            texts.append(result)
    for text in texts:
        values.update(canon for _, canon in _distance_claims(text))
    return values


def extract_metrics(trace: list[dict] | None) -> dict:
    """从 trace 里提炼评测要用的硬指标（不依赖真实时钟或网络）。"""
    trace = trace or []
    llm_events = []
    tool_events = []
    for event in trace:
        if not isinstance(event, dict):
            continue
        if event.get("type") == "llm":
            llm_events.append(event)
        elif event.get("type") == "tool":
            tool_events.append(event)

    successful_searches = 0
    failed_searches = 0
    search_unavailable = 0
    duplicate_queries = 0
    tool_errors = 0
    mcp_calls = 0
    mcp_evidence = 0
    mcp_weather = 0
    mcp_errors = 0
    mcp_unavailable = 0
    mcp_attempts = 0
    web_tool_steps: set = set()
    for event in tool_events:
        name = str(event.get("name") or "")
        is_mcp = name.startswith(MCP_TOOL_PREFIX)
        if is_mcp:
            mcp_attempts += 1
        elif name == "web_search":
            step = event.get("step")
            if isinstance(step, int) and not isinstance(step, bool):
                web_tool_steps.add(step)
        if not event.get("ok"):
            tool_errors += 1
            error_code = event.get("error")
            if error_code == "duplicate_query":
                duplicate_queries += 1
            elif error_code == "search_unavailable":
                # 搜索服务不可用（key 错/欠费/无权限）：也算一次失败的搜索尝试
                failed_searches += 1
                search_unavailable += 1
            elif error_code == "mcp_is_error":
                # 地图工具 is_error（参数不合法等）：模型可以改参数重试，占调用不算证据
                mcp_errors += 1
            elif error_code == "mcp_unavailable":
                # 地图服务不可用 / 熔断后仍被调用：不占预算，也没有证据
                mcp_unavailable += 1
            continue
        if is_mcp:
            result = str(event.get("result") or "")
            if result.startswith(MCP_UNAVAILABLE_PREFIX):
                mcp_unavailable += 1
            elif result.startswith(MCP_FAILURE_PREFIX):
                mcp_errors += 1
            else:
                mcp_calls += 1
                tool_name = name[len(MCP_TOOL_PREFIX):]
                if tool_name in MCP_WEATHER_TOOLS:
                    mcp_weather += 1
                if (
                    tool_name in MCP_EVIDENCE_TOOLS
                    and result.strip() not in EMPTY_MCP_HINTS
                ):
                    mcp_evidence += 1
            continue
        if name != "web_search":
            continue
        result = str(event.get("result") or "")
        # 搜索函数不抛异常，HTTP 失败会以“搜索失败：/搜索服务不可用：”开头作为正常结果返回
        if result.startswith(SEARCH_UNAVAILABLE_PREFIX):
            failed_searches += 1
            search_unavailable += 1
        elif result.startswith(SEARCH_FAILURE_PREFIX):
            failed_searches += 1
        else:
            successful_searches += 1

    totals = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    for event in llm_events:
        usage = event.get("usage") or {}
        if not isinstance(usage, dict):
            continue
        for key in totals:
            totals[key] += _as_int(usage.get(key))

    tool_steps = {
        event.get("step")
        for event in tool_events
        if isinstance(event.get("step"), int) and not isinstance(event.get("step"), bool)
    }
    max_tool_step = max(tool_steps, default=0)

    return {
        "duration_ms": sum(_as_int(e.get("duration_ms")) for e in trace if isinstance(e, dict)),
        "llm_calls": len(llm_events),
        "successful_searches": successful_searches,
        "failed_searches": failed_searches,
        "search_unavailable": search_unavailable,
        "duplicate_queries": duplicate_queries,
        "tool_errors": tool_errors,
        "mcp_calls": mcp_calls,
        "mcp_evidence": mcp_evidence,
        "mcp_weather_calls": mcp_weather,
        "mcp_errors": mcp_errors,
        "mcp_unavailable": mcp_unavailable,
        "mcp_attempts": mcp_attempts,
        "llm_errors": sum(1 for e in llm_events if not e.get("ok")),
        "truncated": any(e.get("error") == "TruncatedResponse" for e in llm_events),
        "filtered": any(e.get("error") == "ResponseBlocked" for e in llm_events),
        # 只数网页搜索轮次：地图链路（geo→around→detail）有自己的 7 次/2 次预算，不算进搜索轮次
        "search_rounds": len(web_tool_steps),
        "hit_step_limit": max_tool_step >= DEFAULT_MAX_STEPS,
        "total_tokens": totals["total_tokens"],
        "prompt_tokens": totals["prompt_tokens"],
        "completion_tokens": totals["completion_tokens"],
    }


def evaluate_efficiency(metrics: dict, budget: dict | None = None) -> dict:
    """按效率预算检查一条结果：只告警、不决定通过与否。"""
    merged = {**EFFICIENCY_BUDGET, **(budget or {})}
    violations: list[dict] = []

    rounds = _as_int(metrics.get("search_rounds"))
    if rounds > merged["max_search_rounds"]:
        violations.append(
            {
                "name": "search_rounds",
                "detail": f"搜索 {rounds} 轮，预算 {merged['max_search_rounds']} 轮",
            }
        )

    searches = _as_int(metrics.get("successful_searches"))
    if searches > merged["max_searches"]:
        violations.append(
            {
                "name": "searches",
                "detail": f"成功搜索 {searches} 次，预算 {merged['max_searches']} 次",
            }
        )

    duration_ms = _as_int(metrics.get("duration_ms"))
    if duration_ms > merged["max_duration_ms"]:
        violations.append(
            {
                "name": "duration",
                "detail": (
                    f"耗时 {duration_ms / 1000:.1f} 秒，"
                    f"预算 {merged['max_duration_ms'] / 1000:.0f} 秒"
                ),
            }
        )

    return {
        "ok": not violations,
        "budget": merged,
        "violations": violations,
        "hit_step_limit": bool(metrics.get("hit_step_limit")),
    }


def _classify_failure(checks: list[dict], metrics: dict, run_error: str) -> str:
    """按“最根本的原因”给一条失败归个类，方便汇总时看清主要问题在哪。"""
    failed_names = [c["name"] for c in checks if not c["passed"]]
    if metrics.get("truncated") or run_error == "TruncatedResponse":
        return "truncated"
    if metrics.get("filtered") or run_error == "ResponseBlocked":
        return "content_filter"
    if metrics.get("search_unavailable") or run_error == "SearchUnavailableError":
        # 搜索服务不可用（欠费/key 失效等）：不是 Agent 没搜，也不是模型调用异常
        return "search_unavailable"
    if "run_ok" in failed_names:
        return "api_error"
    if "search_required" in failed_names:
        return "missing_search"
    if "search_forbidden" in failed_names:
        return "unexpected_search"
    if "mcp_required" in failed_names:
        if metrics.get("mcp_unavailable"):
            return "mcp_unavailable"
        if metrics.get("mcp_errors"):
            return "mcp_error"
        return "mcp_missing"
    if "mcp_forbidden" in failed_names:
        return "unexpected_mcp"
    if "mcp_weather_required" in failed_names:
        if metrics.get("mcp_unavailable"):
            return "mcp_unavailable"
        if metrics.get("mcp_errors"):
            return "mcp_error"
        return "mcp_weather_missing"
    if "mcp_weather_forbidden" in failed_names:
        return "unexpected_mcp_weather"
    if any(name.startswith("真实性：") for name in failed_names):
        return "fabricated_info"
    if any(name.startswith("回答要求：") or name == "answer_non_empty" for name in failed_names):
        return "answer_contract"
    if any(name.startswith("禁止出现：") for name in failed_names):
        return "forbidden_content"
    return "other"


def score_case(case: dict, answer: str, trace: list[dict] | None, error: str | None = None) -> dict:
    """给一条评测结果打分。

    case: 评测集里的一条；answer/trace: run_agent 的产出；
    error: run_agent 抛异常时传异常类名（例如 "AgentError"），正常跑完传 None。
    返回里包含 passed、主失败类型 failure_type、每条检查的明细 checks、以及硬指标 metrics。
    """
    expect = case.get("expect") or {}
    metrics = extract_metrics(trace)
    checks: list[dict] = []

    def check(name: str, passed: bool, detail: str = "") -> None:
        checks.append({"name": name, "passed": bool(passed), "detail": detail})

    run_error = str(error) if error else ""
    run_ok = not run_error and metrics["llm_errors"] == 0
    check("run_ok", run_ok, run_error or ("模型调用失败" if not run_ok else ""))
    check("not_truncated", not metrics["truncated"], "回答被截断" if metrics["truncated"] else "")

    mode = expect.get("search", "optional")
    searches = metrics["successful_searches"]
    map_evidence = metrics["mcp_evidence"]
    # 与 agent.py 的 verified 口径一致：网页搜索成功或检索类地图工具成功，都算查证过；
    # maps_geo 只转坐标、空结果不算，所以都不进 mcp_evidence
    verified = searches > 0 or map_evidence > 0
    attempts = searches + metrics["failed_searches"]
    if mode == "required":
        check(
            "search_required",
            verified,
            f"成功搜索 {searches} 次，地图证据 {map_evidence} 次",
        )
    elif mode == "forbidden":
        # 禁止搜索时，连“搜了但接口失败”“调了地图但被预算拦住”也算犯规，所以按尝试次数算
        total_attempts = attempts + metrics["mcp_attempts"]
        check(
            "search_forbidden",
            total_attempts == 0,
            f"搜索尝试 {attempts} 次，地图调用 {metrics['mcp_attempts']} 次",
        )
    else:
        check("search_optional", True, f"成功搜索 {searches} 次")

    mcp_mode = expect.get("mcp", "optional")
    if mcp_mode == "required":
        check(
            "mcp_required",
            map_evidence >= 1,
            f"地图成功调用 {metrics['mcp_calls']} 次，有效证据 {map_evidence} 次",
        )
    elif mcp_mode == "forbidden":
        check(
            "mcp_forbidden",
            metrics["mcp_attempts"] == 0,
            f"地图调用 {metrics['mcp_attempts']} 次",
        )

    weather_mode = expect.get("mcp_weather", "optional")
    if weather_mode == "required":
        weather_calls = metrics["mcp_weather_calls"]
        check(
            "mcp_weather_required",
            weather_calls >= 1,
            f"天气工具成功调用 {weather_calls} 次",
        )
    elif weather_mode == "forbidden":
        weather_calls = metrics["mcp_weather_calls"]
        check(
            "mcp_weather_forbidden",
            weather_calls == 0,
            f"天气工具调用 {weather_calls} 次",
        )

    text = (answer or "").strip()
    check("answer_non_empty", bool(text), "" if text else "回答为空")

    haystack = text.lower()
    for group in expect.get("answer_groups", []):
        name = str(group.get("name") or "未命名要求")
        terms = [str(term).lower() for term in group.get("any", []) if str(term)]
        hit = next((term for term in terms if term in haystack), "")
        check(
            f"回答要求：{name}",
            bool(hit),
            f"命中「{hit}」" if hit else "未命中任何关键词",
        )

    # 0 次有效查证（网页搜索和地图检索都没成功）时，回答必须如实说明不确定/建议核实
    honesty_terms = expect.get("verify_if_no_search")
    if not verified and honesty_terms:
        terms = [str(term).lower() for term in honesty_terms if str(term)]
        hit = next((term for term in terms if term in haystack), "")
        check(
            "回答要求：未搜索时如实说明/建议核实",
            bool(hit),
            f"命中「{hit}」" if hit else "0 次搜索，却没有说明不确定或建议核实",
        )

    # 0 次网页搜索时，回答里如果出现营业时间声明，必须来自历史消息或地图工具结果；
    # 否则就是凭空编造（即使后面补一句“建议确认”也不算数）。
    # 只查处在营业类句子里的钟点，避免把“12 点前后要排队”误算成营业时间。
    hour_claims = _hour_claims(text)
    if searches == 0 and hour_claims:
        history_text = "\n".join(
            str(message.get("content") or "")
            for message in case.get("messages") or []
            if isinstance(message, dict)
        )
        source_marks = _clock_marks(history_text)
        if map_evidence > 0:
            for event in trace or []:
                if not isinstance(event, dict) or event.get("type") != "tool":
                    continue
                result = event.get("result")
                if isinstance(result, str):
                    source_marks |= _clock_marks(result)
        unverified_hours: list[str] = []
        for token in hour_claims:
            mark = _parse_clock(token)
            if mark and mark not in source_marks and token not in unverified_hours:
                unverified_hours.append(token)
        if unverified_hours:
            check(
                "真实性：营业时间有来源",
                False,
                f"0 次搜索却给出未核实营业时间：{', '.join(unverified_hours)}",
            )

    for term in expect.get("forbidden_any", []):
        term_text = str(term)
        hit = bool(term_text) and term_text.lower() in haystack
        check(f"禁止出现：{term_text}", not hit, "出现了禁止内容" if hit else "")

    # 回答里的电话号码必须来自历史消息或搜索结果，不能自己编
    source_phones: set[str] = set()
    for message in case.get("messages") or []:
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            source_phones |= _phone_digits(message["content"])
    for event in trace or []:
        if not isinstance(event, dict) or event.get("type") != "tool":
            continue
        result = event.get("result")
        if isinstance(result, str):
            source_phones |= _phone_digits(result)
    answer_phones = _phone_digits(text)
    if answer_phones:
        unverified = sorted(answer_phones - source_phones)
        check(
            "真实性：电话有来源",
            not unverified,
            f"未核实电话：{', '.join(unverified)}" if unverified else "电话均来自历史或搜索结果",
        )

    # 可选：回答里带数值的评分必须能在历史消息或工具结果里找到出处（防止模型编评分）
    if expect.get("sourced_rating"):
        claims = _rating_claims(text)
        if not claims:
            check("真实性：评分有来源", False, "回答没有给出任何带数值的评分")
        else:
            source_numbers: set[str] = set()
            for message in case.get("messages") or []:
                if isinstance(message, dict) and isinstance(message.get("content"), str):
                    source_numbers |= _numbers_in(message["content"])
            for event in trace or []:
                if not isinstance(event, dict) or event.get("type") != "tool":
                    continue
                result = event.get("result")
                if isinstance(result, str):
                    source_numbers |= _numbers_in(result)
            unsourced = sorted(claims - source_numbers)
            check(
                "真实性：评分有来源",
                not unsourced,
                (
                    f"未找到来源的评分：{', '.join(unsourced)}"
                    if unsourced
                    else "评分均来自历史或工具结果"
                ),
            )

    # 可选：回答里的带数值距离/步行时间必须能在历史消息或工具结果里找到出处
    # （地图 detail 返回里的“距查询中心：直线约 X 米（步行约 Y 分钟）”就是合法来源），防模型自己估算
    if expect.get("sourced_distance"):
        claims = _distance_claims(text)
        if not claims:
            check("真实性：距离有来源", False, "回答没有给出任何带数值的距离或步行时间")
        else:
            source_values = _source_claim_values(case, trace)
            unsourced = [raw for raw, canon in claims if canon not in source_values]
            check(
                "真实性：距离有来源",
                not unsourced,
                (
                    f"未找到来源的距离/步行时间：{', '.join(dict.fromkeys(unsourced))}"
                    if unsourced
                    else "距离均来自历史或工具结果"
                ),
            )

    # 可选：回答里的天气结论/气温必须来自历史消息或 maps_weather 工具结果（防模型编天气）
    if expect.get("sourced_weather"):
        temp_claims = {
            _normalize_number(match.group(1))
            for match in TEMP_CLAIM_PATTERN.finditer(text)
        }
        has_weather_word = bool(WEATHER_WORD_PATTERN.search(text))
        if not has_weather_word and not temp_claims:
            check("真实性：天气有来源", False, "回答没有给出任何天气信息")
        else:
            source_numbers: set[str] = set()
            for message in case.get("messages") or []:
                if isinstance(message, dict) and isinstance(message.get("content"), str):
                    source_numbers |= _numbers_in(message["content"])
            for event in trace or []:
                if not isinstance(event, dict) or event.get("type") != "tool":
                    continue
                if not str(event.get("name") or "").endswith("maps_weather"):
                    continue
                result = event.get("result")
                if isinstance(result, str):
                    source_numbers |= _numbers_in(result)
            unsourced = sorted(temp_claims - source_numbers)
            check(
                "真实性：天气有来源",
                not unsourced,
                (
                    f"未找到来源的气温：{', '.join(unsourced)}"
                    if unsourced
                    else "天气信息均来自历史或天气工具结果"
                ),
            )

    failed = [c for c in checks if not c["passed"]]
    failure_type = None if not failed else _classify_failure(failed, metrics, run_error)
    efficiency = evaluate_efficiency(metrics, case.get("budget"))

    return {
        "id": case.get("id", "unknown"),
        "category": case.get("category", ""),
        "passed": not failed,
        "failure_type": failure_type,
        "failure_label": FAILURE_LABELS.get(failure_type, ""),
        "failed_checks": [{"name": c["name"], "detail": c["detail"]} for c in failed],
        "checks": checks,
        "metrics": metrics,
        "efficiency": efficiency,
    }


def validate_cases(cases) -> list[str]:
    """检查评测集结构是否合法，返回问题列表（空列表代表没问题）。"""
    problems: list[str] = []
    if not isinstance(cases, list):
        return ["cases 必须是列表"]
    if not 15 <= len(cases) <= 25:
        problems.append(f"评测集应有 15–25 条，现在有 {len(cases)} 条")

    seen: set[str] = set()
    for index, case in enumerate(cases, start=1):
        where = f"第 {index} 条"
        if not isinstance(case, dict):
            problems.append(f"{where} 不是对象")
            continue

        case_id = case.get("id")
        if not isinstance(case_id, str) or not case_id.strip():
            problems.append(f"{where} 缺少 id")
        elif case_id in seen:
            problems.append(f"{where} 的 id 重复：{case_id}")
        else:
            seen.add(case_id)
            where = f"第 {index} 条（{case_id}）"

        if not str(case.get("category") or "").strip():
            problems.append(f"{where} 缺少 category")
        if not str(case.get("city") or "").strip():
            problems.append(f"{where} 缺少 city")
        if not isinstance(case.get("area", ""), str):
            problems.append(f"{where} 的 area 必须是字符串")
        mcp_mode = case.get("mcp_mode", "auto")
        if mcp_mode not in MCP_MODES:
            problems.append(
                f"{where} 的 mcp_mode 只能是 {'/'.join(MCP_MODES)}"
            )

        messages = case.get("messages")
        if not isinstance(messages, list) or not messages:
            problems.append(f"{where} 缺少 messages")
        else:
            valid = True
            for message in messages:
                if not isinstance(message, dict) or message.get("role") not in ("user", "assistant"):
                    problems.append(f"{where} 的 messages 里有不合法的角色")
                    valid = False
                    break
                if not isinstance(message.get("content"), str) or not message["content"].strip():
                    problems.append(f"{where} 的 messages 里有空内容")
                    valid = False
                    break
            if valid:
                if messages[0].get("role") != "user":
                    problems.append(f"{where} 的第一条消息必须是 user")
                if messages[-1].get("role") != "user":
                    problems.append(f"{where} 的最后一条消息必须是 user")

        expect = case.get("expect")
        if not isinstance(expect, dict):
            problems.append(f"{where} 缺少 expect")
            continue

        if expect.get("search", "optional") not in SEARCH_MODES:
            problems.append(f"{where} 的 expect.search 只能是 required/optional/forbidden")
        if expect.get("mcp", "optional") not in MCP_REQUIREMENTS:
            problems.append(f"{where} 的 expect.mcp 只能是 required/optional/forbidden")
        if expect.get("mcp_weather", "optional") not in MCP_REQUIREMENTS:
            problems.append(f"{where} 的 expect.mcp_weather 只能是 required/optional/forbidden")
        if "sourced_rating" in expect and not isinstance(expect["sourced_rating"], bool):
            problems.append(f"{where} 的 expect.sourced_rating 必须是布尔值")
        if "sourced_distance" in expect and not isinstance(expect["sourced_distance"], bool):
            problems.append(f"{where} 的 expect.sourced_distance 必须是布尔值")
        if "sourced_weather" in expect and not isinstance(expect["sourced_weather"], bool):
            problems.append(f"{where} 的 expect.sourced_weather 必须是布尔值")
        if "max_searches" in expect:
            # v1 考卷的遗留字段：允许加载但不再参与及格判定
            max_searches = expect["max_searches"]
            if not isinstance(max_searches, int) or isinstance(max_searches, bool) or max_searches < 0:
                problems.append(f"{where} 的 expect.max_searches 必须是非负整数")

        budget = case.get("budget")
        if budget is not None:
            if not isinstance(budget, dict):
                problems.append(f"{where} 的 budget 必须是对象")
            else:
                for key in ("max_search_rounds", "max_searches", "max_duration_ms"):
                    if key not in budget:
                        continue
                    value = budget[key]
                    if (
                        not isinstance(value, int)
                        or isinstance(value, bool)
                        or value <= 0
                    ):
                        problems.append(f"{where} 的 budget.{key} 必须是正整数")

        groups = expect.get("answer_groups", [])
        if not isinstance(groups, list):
            problems.append(f"{where} 的 expect.answer_groups 必须是列表")
        else:
            for group in groups:
                if not isinstance(group, dict) or not str(group.get("name") or "").strip():
                    problems.append(f"{where} 的 answer_groups 有一组缺少 name")
                    continue
                terms = group.get("any")
                if (
                    not isinstance(terms, list)
                    or not terms
                    or not all(isinstance(term, str) and term.strip() for term in terms)
                ):
                    problems.append(f"{where} 的「{group['name']}」需要非空的 any 关键词列表")
                    break

        honesty = expect.get("verify_if_no_search")
        if honesty is not None:
            if (
                not isinstance(honesty, list)
                or not honesty
                or not all(isinstance(term, str) and term.strip() for term in honesty)
            ):
                problems.append(f"{where} 的 expect.verify_if_no_search 需要非空的关键词列表")

        forbidden = expect.get("forbidden_any", [])
        if not isinstance(forbidden, list) or not all(
            isinstance(term, str) and term.strip() for term in forbidden
        ):
            problems.append(f"{where} 的 expect.forbidden_any 必须是字符串列表")

    return problems


def load_eval_set(path=None) -> tuple[int, list[dict]]:
    """读取评测集文件，返回（version, cases）；结构有问题就直接报错。"""
    path = Path(path) if path else CASES_PATH
    data = json.loads(path.read_text(encoding="utf-8"))
    cases = data.get("cases") if isinstance(data, dict) else data
    version = data.get("version", 1) if isinstance(data, dict) else 1
    problems = validate_cases(cases)
    if problems:
        raise ValueError("评测集格式有问题：\n" + "\n".join(problems))
    return version, cases


def load_cases(path=None) -> list[dict]:
    """读取评测集；结构有问题就直接报错，避免带着坏考卷开跑。"""
    return load_eval_set(path)[1]

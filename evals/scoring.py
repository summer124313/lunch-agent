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
    for event in tool_events:
        if not event.get("ok"):
            tool_errors += 1
            if event.get("error") == "duplicate_query":
                duplicate_queries += 1
            elif event.get("error") == "search_unavailable":
                # 搜索服务不可用（key 错/欠费/无权限）：也算一次失败的搜索尝试
                failed_searches += 1
                search_unavailable += 1
            continue
        if event.get("name") != "web_search":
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
        "llm_errors": sum(1 for e in llm_events if not e.get("ok")),
        "truncated": any(e.get("error") == "TruncatedResponse" for e in llm_events),
        "filtered": any(e.get("error") == "ResponseBlocked" for e in llm_events),
        "search_rounds": len(tool_steps),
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
    attempts = searches + metrics["failed_searches"]
    if mode == "required":
        check("search_required", searches >= 1, f"成功搜索 {searches} 次")
    elif mode == "forbidden":
        # 禁止搜索时，连“搜了但接口失败”也算犯规，所以按尝试次数算
        check("search_forbidden", attempts == 0, f"搜索尝试 {attempts} 次")
    else:
        check("search_optional", True, f"成功搜索 {searches} 次")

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

    # 0 次成功搜索时，回答必须如实说明不确定/建议核实（不能凭空给营业时间、地址等）
    honesty_terms = expect.get("verify_if_no_search")
    if searches == 0 and honesty_terms:
        terms = [str(term).lower() for term in honesty_terms if str(term)]
        hit = next((term for term in terms if term in haystack), "")
        check(
            "回答要求：未搜索时如实说明/建议核实",
            bool(hit),
            f"命中「{hit}」" if hit else "0 次搜索，却没有说明不确定或建议核实",
        )

    # 0 次成功搜索时，回答里如果出现具体营业时间，必须是历史消息里已有的；
    # 否则就是凭空编造（即使后面补一句“建议确认”也不算数）
    if searches == 0 and any(word in text for word in HOURS_KEYWORDS):
        history_text = "\n".join(
            str(message.get("content") or "")
            for message in case.get("messages") or []
            if isinstance(message, dict)
        )
        history_marks = _clock_marks(history_text)
        unverified_hours: list[str] = []
        for match in CLOCK_PATTERN.finditer(text):
            token = match.group(0)
            mark = _parse_clock(token)
            if mark and mark not in history_marks and token not in unverified_hours:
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
    if not 15 <= len(cases) <= 20:
        problems.append(f"评测集应有 15–20 条，现在有 {len(cases)} 条")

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

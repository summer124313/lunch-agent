"""评测规则：给单条评测结果打分。

只做规则判定：行为指标来自 trace（有没有搜、搜了几次、有没有截断/异常），
回答契约靠关键词组（是否给出首选结论、是否提缺点/价格等），不调用额外模型。
"""

import json
from pathlib import Path

CASES_PATH = Path(__file__).with_name("cases.json")
DEFAULT_MAX_SEARCHES = 3
SEARCH_FAILURE_PREFIX = "搜索失败："
SEARCH_MODES = ("required", "optional", "forbidden")

FAILURE_LABELS = {
    "api_error": "接口/运行异常",
    "truncated": "回答被截断",
    "missing_search": "该搜没搜",
    "unexpected_search": "不该搜却搜了",
    "too_many_searches": "搜索次数超限",
    "answer_contract": "回答缺必要内容",
    "forbidden_content": "出现禁止内容",
    "other": "其他失败",
}


def _as_int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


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
    duplicate_queries = 0
    tool_errors = 0
    for event in tool_events:
        if not event.get("ok"):
            tool_errors += 1
            if event.get("error") == "duplicate_query":
                duplicate_queries += 1
            continue
        if event.get("name") != "web_search":
            continue
        result = str(event.get("result") or "")
        # 搜索函数不抛异常，HTTP 失败会以“搜索失败：”开头作为正常结果返回，这里要单独区分
        if result.startswith(SEARCH_FAILURE_PREFIX):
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

    return {
        "duration_ms": sum(_as_int(e.get("duration_ms")) for e in trace if isinstance(e, dict)),
        "llm_calls": len(llm_events),
        "successful_searches": successful_searches,
        "failed_searches": failed_searches,
        "duplicate_queries": duplicate_queries,
        "tool_errors": tool_errors,
        "llm_errors": sum(1 for e in llm_events if not e.get("ok")),
        "truncated": any(e.get("error") == "TruncatedResponse" for e in llm_events),
        "total_tokens": totals["total_tokens"],
        "prompt_tokens": totals["prompt_tokens"],
        "completion_tokens": totals["completion_tokens"],
    }


def _classify_failure(checks: list[dict], metrics: dict, run_error: str) -> str:
    """按“最根本的原因”给一条失败归个类，方便汇总时看清主要问题在哪。"""
    failed_names = [c["name"] for c in checks if not c["passed"]]
    if metrics.get("truncated") or run_error == "TruncatedResponse":
        return "truncated"
    if "run_ok" in failed_names:
        return "api_error"
    if "search_required" in failed_names:
        return "missing_search"
    if "search_forbidden" in failed_names:
        return "unexpected_search"
    if "max_searches" in failed_names:
        return "too_many_searches"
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

    max_searches = expect.get("max_searches", DEFAULT_MAX_SEARCHES)
    check("max_searches", searches <= max_searches, f"成功搜索 {searches} 次，上限 {max_searches}")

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

    for term in expect.get("forbidden_any", []):
        term_text = str(term)
        hit = bool(term_text) and term_text.lower() in haystack
        check(f"禁止出现：{term_text}", not hit, "出现了禁止内容" if hit else "")

    failed = [c for c in checks if not c["passed"]]
    failure_type = None if not failed else _classify_failure(failed, metrics, run_error)

    return {
        "id": case.get("id", "unknown"),
        "category": case.get("category", ""),
        "passed": not failed,
        "failure_type": failure_type,
        "failure_label": FAILURE_LABELS.get(failure_type, ""),
        "failed_checks": [{"name": c["name"], "detail": c["detail"]} for c in failed],
        "checks": checks,
        "metrics": metrics,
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
        max_searches = expect.get("max_searches", DEFAULT_MAX_SEARCHES)
        if not isinstance(max_searches, int) or isinstance(max_searches, bool) or max_searches < 0:
            problems.append(f"{where} 的 expect.max_searches 必须是非负整数")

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

        forbidden = expect.get("forbidden_any", [])
        if not isinstance(forbidden, list) or not all(
            isinstance(term, str) and term.strip() for term in forbidden
        ):
            problems.append(f"{where} 的 expect.forbidden_any 必须是字符串列表")

    return problems


def load_cases(path=None) -> list[dict]:
    """读取评测集；结构有问题就直接报错，避免带着坏考卷开跑。"""
    path = Path(path) if path else CASES_PATH
    data = json.loads(path.read_text(encoding="utf-8"))
    cases = data.get("cases") if isinstance(data, dict) else data
    problems = validate_cases(cases)
    if problems:
        raise ValueError("评测集格式有问题：\n" + "\n".join(problems))
    return cases

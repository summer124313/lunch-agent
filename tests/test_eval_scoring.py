"""评测打分器测试：不联网、不花钱，锁住“考卷 + 阅卷规则”。"""

import copy

from evals.scoring import (
    CASES_PATH,
    FAILURE_LABELS,
    extract_metrics,
    load_cases,
    score_case,
    validate_cases,
)

GOOD_ANSWER = "1. A 店，人均 45 元，缺点是饭点要排队。\n今天最推荐 A 店。"

FULL_EXPECT = {
    "search": "required",
    "max_searches": 3,
    "answer_groups": [
        {"name": "首选结论", "any": ["最推荐", "首选"]},
        {"name": "提到缺点", "any": ["缺点", "排队"]},
    ],
}


def llm_event(ok=True, error=None, usage=None, duration_ms=100):
    event = {"type": "llm", "step": 1, "duration_ms": duration_ms, "ok": ok}
    if error:
        event["error"] = error
    else:
        event["finish_reason"] = "stop"
        event["usage"] = usage or {}
    return event


def tool_event(
    result="以下是网页搜索结果：A 店人均 45 元",
    ok=True,
    error=None,
    name="web_search",
    duration_ms=50,
):
    event = {"type": "tool", "step": 1, "name": name, "duration_ms": duration_ms, "ok": ok}
    if ok:
        event["query"] = "北京 国贸 午饭"
        event["result"] = result
    if error:
        event["error"] = error
    return event


def make_case(expect):
    return {
        "id": "demo",
        "category": "测试",
        "city": "北京",
        "area": "国贸",
        "messages": [{"role": "user", "content": "午饭吃什么"}],
        "expect": expect,
    }


def failed_names(result):
    return [check["name"] for check in result["failed_checks"]]


def test_full_contract_passes():
    trace = [llm_event(), tool_event(), llm_event(usage={"total_tokens": 321})]
    result = score_case(make_case(FULL_EXPECT), GOOD_ANSWER, trace)

    assert result["passed"] is True
    assert result["failure_type"] is None
    assert result["failed_checks"] == []
    assert result["metrics"]["successful_searches"] == 1
    assert result["metrics"]["total_tokens"] == 321
    assert result["metrics"]["llm_calls"] == 2
    assert result["metrics"]["duration_ms"] == 250


def test_required_search_missing_fails():
    result = score_case(make_case(FULL_EXPECT), GOOD_ANSWER, [llm_event()])

    assert result["passed"] is False
    assert result["failure_type"] == "missing_search"
    assert "search_required" in failed_names(result)


def test_forbidden_search_fails_when_it_searches():
    case = make_case({"search": "forbidden", "max_searches": 0})
    result = score_case(case, "我只能帮你推荐午餐。", [llm_event(), tool_event(), llm_event()])
    assert result["failure_type"] == "unexpected_search"
    assert "search_forbidden" in failed_names(result)

    # 搜了但接口失败，也算犯规
    failed_trace = [llm_event(), tool_event(result="搜索失败：搜索接口返回 HTTP 500，请稍后再试。"), llm_event()]
    result = score_case(case, "我只能帮你推荐午餐。", failed_trace)
    assert result["failure_type"] == "unexpected_search"


def test_too_many_searches_fails():
    trace = [llm_event()] + [tool_event(result=f"结果 {i}") for i in range(4)]
    result = score_case(make_case(FULL_EXPECT), GOOD_ANSWER, trace)

    assert result["failure_type"] == "too_many_searches"
    assert "max_searches" in failed_names(result)
    assert result["metrics"]["successful_searches"] == 4


def test_truncated_answer_is_classified_first():
    trace = [llm_event(), tool_event(), llm_event(ok=False, error="TruncatedResponse")]
    result = score_case(make_case(FULL_EXPECT), GOOD_ANSWER, trace)

    assert result["passed"] is False
    assert result["failure_type"] == "truncated"
    assert result["failure_label"] == FAILURE_LABELS["truncated"]
    assert "not_truncated" in failed_names(result)


def test_agent_error_is_api_error():
    trace = [llm_event(ok=False, error="RuntimeError")]
    result = score_case(make_case(FULL_EXPECT), "", trace, error="AgentError")

    assert result["failure_type"] == "api_error"
    assert "run_ok" in failed_names(result)


def test_missing_answer_group_fails_with_its_name():
    answer = "1. A 店，人均 45 元。\n今天最推荐 A 店。"
    result = score_case(make_case(FULL_EXPECT), answer, [llm_event(), tool_event()])

    assert result["failure_type"] == "answer_contract"
    assert "回答要求：提到缺点" in failed_names(result)
    assert "回答要求：首选结论" not in failed_names(result)


def test_forbidden_content_fails():
    expect = dict(FULL_EXPECT, forbidden_any=["按你的要求不搜索"])
    answer = GOOD_ANSWER + "\n按你的要求不搜索，直接给你推荐。"
    result = score_case(make_case(expect), answer, [llm_event(), tool_event()])

    assert result["failure_type"] == "forbidden_content"
    assert any(name.startswith("禁止出现：") for name in failed_names(result))


def test_failed_search_does_not_count_as_successful():
    trace = [tool_event(result="搜索失败：搜索接口返回 HTTP 500，请稍后再试。")]
    metrics = extract_metrics(trace)

    assert metrics["successful_searches"] == 0
    assert metrics["failed_searches"] == 1

    result = score_case(make_case(FULL_EXPECT), GOOD_ANSWER, trace)
    assert result["failure_type"] == "missing_search"


def test_duplicate_query_is_not_counted_as_search():
    trace = [
        tool_event(),
        tool_event(ok=False, error="duplicate_query"),
        tool_event(ok=False, error="invalid_arguments"),
    ]
    metrics = extract_metrics(trace)

    assert metrics["successful_searches"] == 1
    assert metrics["duplicate_queries"] == 1
    assert metrics["tool_errors"] == 2


def test_keyword_matching_ignores_case():
    expect = {
        "search": "required",
        "max_searches": 3,
        "answer_groups": [{"name": "面食", "any": ["Noodle", "面"]}],
    }
    result = score_case(make_case(expect), "推荐 Noodle House，人均 40 元。", [llm_event(), tool_event()])

    assert result["passed"] is True


def test_empty_answer_never_passes():
    case = make_case({"search": "optional", "max_searches": 2})
    result = score_case(case, "   ", [])

    assert result["passed"] is False
    assert result["failure_type"] == "answer_contract"
    assert "answer_non_empty" in failed_names(result)


def test_frozen_eval_set_is_valid():
    cases = load_cases()

    assert validate_cases(cases) == []
    assert 15 <= len(cases) <= 20
    assert len({case["id"] for case in cases}) == len(cases)
    assert CASES_PATH.exists()

    modes = {case["expect"].get("search", "optional") for case in cases}
    assert modes == {"required", "optional", "forbidden"}
    categories = {case["category"] for case in cases}
    assert {"标准推荐", "信息不足", "异常输入", "提示注入", "边界问题", "多轮追问"} <= categories


def test_validate_cases_catches_problems():
    cases = load_cases()
    broken = copy.deepcopy(cases)

    broken[0]["id"] = broken[1]["id"]
    broken[2]["expect"]["search"] = "maybe"
    broken[3]["messages"] = []
    broken[4]["expect"]["answer_groups"] = [{"name": "空的", "any": []}]

    problems = "\n".join(validate_cases(broken))
    assert "id 重复" in problems
    assert "required/optional/forbidden" in problems
    assert "缺少 messages" in problems
    assert "非空的 any" in problems

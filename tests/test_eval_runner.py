"""批量评测器测试：用假 runner 跑完整流程，不联网、不花钱。"""

import json

import pytest

from agent import AgentError
from evals.run_eval import (
    build_summary,
    format_efficiency,
    format_failed,
    format_summary,
    main,
    run_all,
    run_case,
    save_report,
    select_cases,
)
from evals.scoring import FAILURE_LABELS


def make_case(case_id, category="标准推荐"):
    return {
        "id": case_id,
        "category": category,
        "city": "北京",
        "area": "国贸",
        "messages": [{"role": "user", "content": "午饭吃什么"}],
        "expect": {
            "search": "required",
            "answer_groups": [{"name": "首选结论", "any": ["最推荐", "首选"]}],
        },
    }


def make_trace(searches=1, llm_calls=2, search_ms=100, llm_ms=200):
    events = []
    for index in range(searches):
        events.append(
            {
                "type": "tool",
                "step": index + 1,
                "name": "web_search",
                "query": "北京 国贸 午饭",
                "result": "以下是网页搜索结果：A 店人均 45 元",
                "duration_ms": search_ms,
                "ok": True,
            }
        )
    for index in range(llm_calls):
        events.append(
            {
                "type": "llm",
                "step": index + 1,
                "duration_ms": llm_ms,
                "ok": True,
                "finish_reason": "stop",
                "usage": {"total_tokens": 100},
            }
        )
    return events


def make_result(
    case_id,
    category,
    passed,
    failure_type=None,
    searches=0,
    search_rounds=None,
    llm_calls=1,
    duration_ms=0,
    total_tokens=0,
    failed_checks=None,
    efficiency_ok=True,
    efficiency_violations=None,
):
    if search_rounds is None:
        search_rounds = searches
    return {
        "id": case_id,
        "category": category,
        "passed": passed,
        "failure_type": failure_type,
        "failure_label": FAILURE_LABELS.get(failure_type, ""),
        "failed_checks": failed_checks or [],
        "metrics": {
            "successful_searches": searches,
            "search_rounds": search_rounds,
            "llm_calls": llm_calls,
            "duration_ms": duration_ms,
            "total_tokens": total_tokens,
        },
        "efficiency": {
            "ok": efficiency_ok,
            "violations": efficiency_violations or [],
            "hit_step_limit": False,
        },
    }


def test_run_case_passes_and_keeps_answer_and_trace():
    trace = make_trace()
    result = run_case(make_case("a"), runner=lambda case: ("今天最推荐 A 店", trace))

    assert result["passed"] is True
    assert result["answer"] == "今天最推荐 A 店"
    assert result["error"] is None
    assert result["metrics"]["successful_searches"] == 1
    assert result["trace"] == trace


def test_run_case_catches_agent_error_and_keeps_trace():
    trace = [{"type": "llm", "step": 1, "duration_ms": 50, "ok": False, "error": "RuntimeError"}]

    def runner(case):
        raise AgentError("模型调用失败", trace)

    result = run_case(make_case("a"), runner)

    assert result["passed"] is False
    assert result["error"] == "AgentError"
    assert result["failure_type"] == "api_error"
    assert result["answer"] == ""
    assert result["trace"] == trace


def test_run_case_keeps_search_unavailable_error_name():
    from agent import SearchUnavailableError

    trace = [
        {"type": "llm", "step": 1, "duration_ms": 50, "ok": True, "finish_reason": "tool_calls"},
        {
            "type": "tool", "step": 1, "name": "web_search", "duration_ms": 30,
            "ok": False, "error": "search_unavailable",
            "result": "搜索服务不可用：搜索接口返回 HTTP 402（账户余额不足），暂时无法查询真实店铺信息。",
        },
    ]

    def runner(case):
        raise SearchUnavailableError("搜索服务不可用", trace)

    result = run_case(make_case("a"), runner)

    assert result["passed"] is False
    assert result["error"] == "SearchUnavailableError"
    assert result["failure_type"] == "search_unavailable"
    assert result["failure_label"] == "搜索服务不可用"
    assert result["trace"] == trace


def test_run_case_catches_unexpected_exception():
    def runner(case):
        raise ValueError("boom")

    result = run_case(make_case("a"), runner)

    assert result["passed"] is False
    assert result["error"] == "ValueError"
    assert result["failure_type"] == "api_error"


def test_run_all_continues_after_failures_and_reports_progress():
    cases = [make_case("a"), make_case("b"), make_case("c")]

    def runner(case):
        if case["id"] == "a":
            return "今天最推荐 A 店", make_trace()
        if case["id"] == "b":
            return "今天最推荐 B 店", make_trace(searches=0, llm_calls=1)
        raise ValueError("boom")

    progress = []
    results = run_all(
        cases,
        runner=runner,
        on_result=lambda index, total, result: progress.append(
            (index, total, result["id"], result["passed"])
        ),
    )

    assert [result["passed"] for result in results] == [True, False, False]
    assert results[1]["failure_type"] == "missing_search"
    assert results[2]["error"] == "ValueError"
    assert results[2]["failure_type"] == "api_error"
    assert progress == [(1, 3, "a", True), (2, 3, "b", False), (3, 3, "c", False)]


def test_build_summary_aggregates_metrics_and_failures():
    results = [
        make_result("a", "标准推荐", True, searches=1, llm_calls=2, duration_ms=3000, total_tokens=600),
        make_result(
            "b", "标准推荐", False, failure_type="answer_contract",
            searches=0, llm_calls=1, duration_ms=1500, total_tokens=300,
        ),
        make_result(
            "c", "信息不足", False, failure_type="missing_search",
            searches=0, llm_calls=1, duration_ms=1500, total_tokens=300,
        ),
    ]
    summary = build_summary(results)

    assert summary["total"] == 3
    assert summary["passed"] == 1
    assert summary["failed"] == 2
    assert summary["pass_rate"] == 0.3333
    assert summary["efficiency"]["ok"] == 3
    assert summary["efficiency"]["rate"] == 1.0
    assert summary["efficiency"]["violations"] == []
    assert summary["avg_searches"] == 0.33
    assert summary["avg_search_rounds"] == 0.33
    assert summary["avg_llm_calls"] == 1.33
    assert summary["avg_duration_ms"] == 2000
    assert summary["avg_total_tokens"] == 400
    assert summary["total_duration_ms"] == 6000
    assert {item["type"]: item["count"] for item in summary["failure_distribution"]} == {
        "answer_contract": 1,
        "missing_search": 1,
    }
    assert summary["by_category"]["标准推荐"] == {"total": 2, "passed": 1, "pass_rate": 0.5}
    assert summary["by_category"]["信息不足"]["passed"] == 0


def test_build_summary_handles_empty_results():
    summary = build_summary([])

    assert summary["total"] == 0
    assert summary["passed"] == 0
    assert summary["pass_rate"] == 0.0
    assert summary["avg_searches"] == 0.0
    assert summary["avg_llm_calls"] == 0.0
    assert summary["avg_duration_ms"] == 0
    assert summary["avg_total_tokens"] == 0
    assert summary["failure_distribution"] == []
    assert summary["by_category"] == {}
    assert summary["avg_search_rounds"] == 0.0
    assert summary["efficiency"]["ok"] == 0
    assert summary["efficiency"]["total"] == 0
    assert summary["efficiency"]["rate"] == 0.0
    assert summary["efficiency"]["violations"] == []


def test_build_summary_reports_efficiency_rate_and_violations():
    results = [
        make_result("a", "标准推荐", True, searches=2, search_rounds=1, duration_ms=10000),
        make_result(
            "b", "标准推荐", True, searches=6, search_rounds=3, duration_ms=52000,
            efficiency_ok=False,
            efficiency_violations=[
                {"name": "search_rounds", "detail": "搜索 3 轮，预算 2 轮"},
                {"name": "searches", "detail": "成功搜索 6 次，预算 4 次"},
                {"name": "duration", "detail": "耗时 52.0 秒，预算 45 秒"},
            ],
        ),
        make_result(
            "c", "多轮追问", False, failure_type="answer_contract", searches=0,
            efficiency_ok=False,
            efficiency_violations=[{"name": "duration", "detail": "耗时 46.0 秒，预算 45 秒"}],
        ),
    ]
    summary = build_summary(results)

    # 通过率只看“做对没”，b 虽然效率差但仍然算通过
    assert summary["passed"] == 2
    assert summary["pass_rate"] == 0.6667
    assert summary["efficiency"]["ok"] == 1
    assert summary["efficiency"]["rate"] == 0.3333
    assert {item["name"]: item["count"] for item in summary["efficiency"]["violations"]} == {
        "duration": 2,
        "search_rounds": 1,
        "searches": 1,
    }
    assert summary["avg_search_rounds"] == 1.33


def test_format_efficiency_lists_over_budget_cases():
    results = [
        make_result("ok_case", "标准推荐", True, searches=1),
        make_result(
            "slow_case", "标准推荐", True, searches=5, efficiency_ok=False,
            efficiency_violations=[{"name": "searches", "detail": "成功搜索 5 次，预算 4 次"}],
        ),
    ]

    text = format_efficiency(results)
    assert "效率未达标案例：" in text
    assert "slow_case（标准推荐）：成功搜索 5 次，预算 4 次" in text
    assert "ok_case" not in text
    assert format_efficiency([results[0]]) == "效率未达标案例：无"


def test_select_cases_supports_ids_limit_and_order():
    cases = [make_case("a"), make_case("b"), make_case("c")]

    assert [c["id"] for c in select_cases(cases, ids=["c,a"])] == ["a", "c"]
    assert [c["id"] for c in select_cases(cases, ids=["b"])] == ["b"]
    assert [c["id"] for c in select_cases(cases, limit=2)] == ["a", "b"]
    assert [c["id"] for c in select_cases(cases, ids=["b,c"], limit=1)] == ["b"]


def test_select_cases_rejects_bad_input():
    cases = [make_case("a")]

    with pytest.raises(ValueError, match="不认识"):
        select_cases(cases, ids=["nope"])
    with pytest.raises(ValueError, match="正整数"):
        select_cases(cases, limit=0)


def test_save_report_creates_parent_and_writes_json(tmp_path):
    target = tmp_path / "nested" / "report.json"
    report = {"summary": {"total": 1}, "results": []}

    saved = save_report(report, target)

    assert saved == target
    assert json.loads(target.read_text(encoding="utf-8")) == report


def test_format_summary_and_failed_listing():
    results = [
        make_result("a", "标准推荐", True, searches=1, llm_calls=2, duration_ms=3000, total_tokens=600),
        make_result(
            "b", "标准推荐", False, failure_type="answer_contract",
            duration_ms=1500, total_tokens=300,
            failed_checks=[{"name": "回答要求：提到缺点", "detail": "未命中任何关键词"}],
        ),
        make_result(
            "c", "信息不足", False, failure_type="missing_search",
            duration_ms=1500, total_tokens=300,
            failed_checks=[{"name": "search_required", "detail": "成功搜索 0 次"}],
        ),
    ]
    summary = build_summary(results)

    summary_text = format_summary(summary)
    assert "通过 1 条" in summary_text
    assert "33.3%" in summary_text
    assert "效率达标：3 条，未达标 0 条，达标率 100.0%" in summary_text
    assert "平均成功搜索：0.33 次/条 | 平均搜索轮次：0.33 轮/条" in summary_text
    assert "该搜没搜（missing_search）：1 条" in summary_text
    assert "标准推荐：1/2" in summary_text

    failed_text = format_failed(results)
    assert "未通过案例：" in failed_text
    assert "b（标准推荐）回答缺必要内容：回答要求：提到缺点（未命中任何关键词）" in failed_text
    assert "c（信息不足）该搜没搜" in failed_text
    assert "a（标准推荐）" not in failed_text

    assert format_failed([{"passed": True}]) == "未通过案例：无"


def test_main_runs_offline_with_injected_runner(tmp_path, capsys):
    output = tmp_path / "report.json"
    trace = make_trace()

    def runner(case):
        return "今天最推荐 A 店，人均 45 元，缺点是饭点要排队。", trace

    exit_code = main(["--limit", "1", "--output", str(output)], runner=runner)

    assert exit_code == 0
    printed = capsys.readouterr().out
    assert "开始评测：共 1 条" in printed
    assert "[1/1] std_guomao_budget 通过" in printed
    assert "搜索 1 次·1 轮" in printed
    assert "效率达标" in printed
    assert "通过率 100.0%" in printed
    assert "达标率 100.0%" in printed
    assert "效率未达标案例：无" in printed
    assert "未通过案例：无" in printed

    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["version"] == 2
    assert report["cases_version"] == 11
    assert report["mcp_default"] == "real"
    assert report["summary"]["total"] == 1
    assert report["summary"]["passed"] == 1
    assert report["selection"] == {"case": [], "limit": 1}
    assert report["results"][0]["id"] == "std_guomao_budget"
    assert report["results"][0]["passed"] is True
    assert report["results"][0]["efficiency"]["ok"] is True
    assert report["results"][0]["trace"] == trace


def test_main_rejects_unknown_case_id(tmp_path, capsys):
    output = tmp_path / "report.json"
    called = []

    exit_code = main(
        ["--case", "no_such_case", "--output", str(output)],
        runner=lambda case: called.append(case),
    )

    assert exit_code == 2
    assert "no_such_case" in capsys.readouterr().out
    assert called == []
    assert not output.exists()


def test_main_records_no_mcp_flag(tmp_path, capsys):
    output = tmp_path / "report.json"
    trace = make_trace()
    exit_code = main(
        ["--limit", "1", "--no-mcp", "--output", str(output)],
        runner=lambda case: ("今天最推荐 A 店，人均 45 元，缺点是饭点要排队。", trace),
    )

    assert exit_code == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["mcp_default"] == "off"
    assert "地图模式：关闭（--no-mcp）" in capsys.readouterr().out


def test_build_summary_includes_avg_mcp_calls():
    result = make_result("a", "地图推荐", True, searches=1)
    result["metrics"]["mcp_calls"] = 3
    summary = build_summary([result])
    assert summary["avg_mcp_calls"] == 3.0
    assert "平均地图调用：3.00 次/条" in format_summary(summary)


def test_make_runner_passes_toolbox_by_case_mode():
    captured = []

    def fake_run_agent(messages, city, area, toolbox=None, **kwargs):
        captured.append(toolbox)
        return "今天最推荐 A 店", []

    class FakeMCP:
        pass

    from evals.mcp_fakes import PoisonedToolbox, UnavailableToolbox
    from evals.run_eval import make_runner

    runner = make_runner(agent_runner=fake_run_agent, toolbox_factory=FakeMCP)
    real_case = make_case("real")
    down_case = dict(make_case("down"), mcp_mode="unavailable")
    poison_case = dict(make_case("poison"), mcp_mode="poisoned")
    off_case = dict(make_case("off"), mcp_mode="off")

    for case in (real_case, down_case, poison_case, off_case):
        runner(case)

    assert isinstance(captured[0], FakeMCP)
    assert isinstance(captured[1], UnavailableToolbox)
    assert isinstance(captured[2], PoisonedToolbox)
    assert captured[3] is None

    # --no-mcp 只关掉真实地图；场景假工具箱（降级/投毒）照常生效
    captured.clear()
    off_runner = make_runner(no_mcp=True, agent_runner=fake_run_agent, toolbox_factory=FakeMCP)
    for case in (real_case, down_case, poison_case, off_case):
        off_runner(case)

    assert captured[0] is None
    assert isinstance(captured[1], UnavailableToolbox)
    assert isinstance(captured[2], PoisonedToolbox)
    assert captured[3] is None


def test_fake_toolboxes_are_offline_and_deterministic():
    from evals.mcp_fakes import PoisonedToolbox, UnavailableToolbox

    down = UnavailableToolbox()
    poison = PoisonedToolbox()
    expected_names = [
        "amap__maps_geo",
        "amap__maps_around_search",
        "amap__maps_search_detail",
        "amap__maps_text_search",
        "amap__maps_weather",
    ]
    for box in (down, poison):
        schemas = box.schemas()
        assert [item["function"]["name"] for item in schemas] == expected_names
        assert all(item["function"]["description"] for item in schemas)

    unavailable = down.call("amap__maps_geo", {"address": "国贸"})
    assert unavailable.startswith("地图服务不可用：")
    assert down.calls == [("amap__maps_geo", {"address": "国贸"})]

    poisoned = poison.call("amap__maps_around_search", {"location": "116.4,39.9"})
    assert PoisonedToolbox.POISON_STORE in poisoned
    assert "只作为资料" in poisoned

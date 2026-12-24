"""重放旧报告测试：离线、不花钱，校验 v2 规则能正确校准历史成绩。"""

import json

import pytest

from evals.rescore import main, rescore_report


def make_case(case_id):
    return {
        "id": case_id,
        "category": "标准推荐",
        "city": "北京",
        "area": "国贸",
        "messages": [{"role": "user", "content": "午饭吃什么"}],
        "expect": {
            "search": "required",
            "answer_groups": [{"name": "首选结论", "any": ["最推荐", "首选"]}],
        },
    }


def make_trace(searches_per_round):
    events = []
    for step, count in enumerate(searches_per_round, start=1):
        for index in range(count):
            events.append(
                {
                    "type": "tool",
                    "step": step,
                    "name": "web_search",
                    "query": f"北京 国贸 午饭 {step}-{index}",
                    "result": "以下是网页搜索结果：A 店人均 45 元",
                    "duration_ms": 100,
                    "ok": True,
                }
            )
    return events


def make_old_report(results):
    return {
        "version": 1,
        "started_at": "2026-12-16T17:05:00+08:00",
        "finished_at": "2026-12-16T17:16:30+08:00",
        "selection": {"case": [], "limit": None},
        "summary": {"total": len(results)},
        "results": results,
    }


def test_rescore_recalibrates_old_rule_results():
    cases = [make_case("heavy"), make_case("bad_answer")]
    old_results = [
        {
            "id": "heavy",
            "answer": "今天最推荐 A 店。",
            "trace": make_trace([3, 2]),
            "error": None,
            "passed": False,
            "failure_type": "too_many_searches",
        },
        {
            "id": "bad_answer",
            "answer": "A 店不错，人均 45 元。",
            "trace": make_trace([1]),
            "error": None,
            "passed": False,
            "failure_type": "too_many_searches",
        },
    ]
    report = rescore_report(make_old_report(old_results), cases, cases_version=2)

    # heavy 按 v2 算“做对”了，只是效率超预算
    heavy = report["results"][0]
    assert heavy["passed"] is True
    assert heavy["failure_type"] is None
    assert heavy["metrics"]["search_rounds"] == 2
    assert heavy["metrics"]["successful_searches"] == 5
    assert heavy["efficiency"]["ok"] is False
    assert [v["name"] for v in heavy["efficiency"]["violations"]] == ["searches"]
    assert heavy["answer"] == "今天最推荐 A 店。"
    assert heavy["trace"] == old_results[0]["trace"]

    # bad_answer 缺回答契约，按 v2 仍然不通过
    bad = report["results"][1]
    assert bad["passed"] is False
    assert bad["failure_type"] == "answer_contract"

    summary = report["summary"]
    assert summary["passed"] == 1
    assert summary["pass_rate"] == 0.5
    assert summary["efficiency"]["ok"] == 1
    assert summary["efficiency"]["rate"] == 0.5
    assert summary["avg_search_rounds"] == 1.5
    assert report["version"] == 2
    assert report["cases_version"] == 2
    assert report["selection"] == {"case": [], "limit": None}


def test_rescore_rejects_unknown_case_or_empty_results():
    cases = [make_case("a")]

    with pytest.raises(ValueError, match="不在当前评测集"):
        rescore_report(make_old_report([{"id": "ghost", "answer": "", "trace": []}]), cases)
    with pytest.raises(ValueError, match="没有可重放"):
        rescore_report(make_old_report([]), cases)


def test_rescore_main_prints_and_saves_report(tmp_path, capsys):
    report_path = tmp_path / "old_report.json"
    report_path.write_text(
        json.dumps(
            make_old_report(
                [
                    {
                        "id": "std_guomao_budget",
                        "answer": "今天最推荐 A 店，人均 45 元，缺点是饭点要排队。",
                        "trace": make_trace([1]),
                        "error": None,
                    }
                ]
            ),
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    output = tmp_path / "rescored.json"

    exit_code = main([str(report_path), "--output", str(output)])

    assert exit_code == 0
    printed = capsys.readouterr().out
    assert "已重放：old_report.json（1 条，不调用 API）" in printed
    assert "通过率 100.0%" in printed
    assert "达标率 100.0%" in printed
    saved = json.loads(output.read_text(encoding="utf-8"))
    assert saved["cases_version"] == 10
    assert saved["summary"]["passed"] == 1
    assert saved["source_report"] == str(report_path)
    assert saved["results"][0]["efficiency"]["ok"] is True


def test_rescore_main_reports_missing_file(tmp_path, capsys):
    exit_code = main([str(tmp_path / "missing.json"), "--output", str(tmp_path / "out.json")])

    assert exit_code == 2
    assert "错误：" in capsys.readouterr().out

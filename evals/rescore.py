"""用当前打分规则离线重放旧评测报告：不调用模型/搜索，不花钱。

用法（在项目根目录）：
    python evals/rescore.py evals/reports/eval_20261216_171630.json
    python evals/rescore.py evals/reports/eval_xxx.json --output evals/reports/rescore_xxx.json
"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from evals.run_eval import (  # noqa: E402
    REPORTS_DIR,
    build_summary,
    format_efficiency,
    format_failed,
    format_result_line,
    format_summary,
    save_report,
)
from evals.scoring import load_eval_set, score_case  # noqa: E402


def rescore_report(report: dict, cases: list[dict], cases_version=None) -> dict:
    """拿旧报告里的 answer/trace/error 按当前考卷和规则重新打分。"""
    by_id = {case["id"]: case for case in cases}
    results: list[dict] = []
    unknown: list[str] = []
    for old in report.get("results") or []:
        case_id = old.get("id") if isinstance(old, dict) else None
        case = by_id.get(case_id)
        if case is None:
            unknown.append(str(case_id))
            continue

        answer = old.get("answer") or ""
        trace = old.get("trace") or []
        result = score_case(case, answer, trace, error=old.get("error"))
        result["answer"] = answer
        result["error"] = old.get("error")
        result["trace"] = trace
        results.append(result)

    if unknown:
        raise ValueError(f"报告里的案例不在当前评测集中：{', '.join(unknown)}")
    if not results:
        raise ValueError("报告里没有可重放的案例结果")

    return {
        "version": 2,
        "cases_version": cases_version,
        "rescored_at": _now_iso(),
        "selection": report.get("selection"),
        "summary": build_summary(results),
        "results": results,
    }


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="用当前打分规则离线重放旧评测报告（不调用 API、不花钱）"
    )
    parser.add_argument("report", help="旧报告路径，例如 evals/reports/eval_20261216_171630.json")
    parser.add_argument("--cases", default=None, help="考卷路径；默认 evals/cases.json")
    parser.add_argument(
        "--output", default=None,
        help="重放后报告保存路径；默认 evals/reports/rescore_<时间>.json",
    )
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        cases_version, cases = load_eval_set(args.cases)
        report_path = Path(args.report)
        report = json.loads(report_path.read_text(encoding="utf-8"))
        new_report = rescore_report(report, cases, cases_version=cases_version)
    except (OSError, ValueError) as exc:
        print(f"错误：{exc}")
        return 2

    new_report["source_report"] = str(report_path)
    output = args.output
    if output is None:
        output = REPORTS_DIR / f"rescore_{datetime.now():%Y%m%d_%H%M%S}.json"
    saved = save_report(new_report, output)

    total = len(new_report["results"])
    print(f"已重放：{report_path.name}（{total} 条，不调用 API）")
    for index, result in enumerate(new_report["results"], start=1):
        print(format_result_line(index, total, result))
    print()
    print(format_summary(new_report["summary"]))
    print(format_efficiency(new_report["results"]))
    print(format_failed(new_report["results"]))
    print(f"重放报告已保存：{saved}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

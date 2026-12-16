"""批量跑评测集：逐条运行 Agent、按规则打分、汇总通过率等指标。

用法（在项目根目录）：
    python evals/run_eval.py
    python evals/run_eval.py --limit 3
    python evals/run_eval.py --case std_guomao_budget
"""

import argparse
import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent import AgentError, run_agent  # noqa: E402
from evals.scoring import FAILURE_LABELS, load_cases, score_case  # noqa: E402

REPORTS_DIR = Path(__file__).with_name("reports")


def _default_runner(case: dict) -> tuple[str, list[dict]]:
    return run_agent(case["messages"], city=case["city"], area=case["area"])


def run_case(case: dict, runner=None) -> dict:
    """跑一条案例并打分；任何异常都落成结果，不中断整场评测。"""
    runner = runner or _default_runner
    error = None
    trace: list[dict] = []
    answer = ""
    try:
        answer, trace = runner(case)
    except AgentError as exc:
        error = "AgentError"
        trace = exc.trace
    except Exception as exc:  # 未预期异常也要记下来，其余案例继续跑
        error = exc.__class__.__name__
        trace = []

    result = score_case(case, answer or "", trace, error=error)
    result["answer"] = answer or ""
    result["error"] = error
    result["trace"] = trace if isinstance(trace, list) else []
    return result


def run_all(cases: list[dict], runner=None, on_result=None) -> list[dict]:
    """逐条跑完；on_result(index, total, result) 用于每跑完一条就打印进度。"""
    results = []
    total = len(cases)
    for index, case in enumerate(cases, start=1):
        result = run_case(case, runner=runner)
        results.append(result)
        if on_result is not None:
            on_result(index, total, result)
    return results


def build_summary(results: list[dict]) -> dict:
    """把逐条结果汇总成成绩单：通过率、平均搜索/调用/耗时/tokens、失败分布、分场景通过。"""
    total = len(results)
    passed = sum(1 for result in results if result.get("passed"))
    metrics = [result.get("metrics") or {} for result in results]

    total_searches = sum(int(item.get("successful_searches") or 0) for item in metrics)
    total_llm_calls = sum(int(item.get("llm_calls") or 0) for item in metrics)
    total_duration_ms = sum(int(item.get("duration_ms") or 0) for item in metrics)
    total_tokens = sum(int(item.get("total_tokens") or 0) for item in metrics)

    failure_counts = Counter(
        result.get("failure_type") or "unknown"
        for result in results
        if not result.get("passed")
    )
    failure_distribution = [
        {"type": failure_type, "label": FAILURE_LABELS.get(failure_type, "未分类失败"), "count": count}
        for failure_type, count in failure_counts.most_common()
    ]

    category_order: list[str] = []
    category_stats: dict[str, dict] = {}
    for result in results:
        category = result.get("category") or "未分类"
        if category not in category_stats:
            category_order.append(category)
            category_stats[category] = {"total": 0, "passed": 0}
        category_stats[category]["total"] += 1
        if result.get("passed"):
            category_stats[category]["passed"] += 1
    by_category = {}
    for category in category_order:
        stats = category_stats[category]
        by_category[category] = {
            "total": stats["total"],
            "passed": stats["passed"],
            "pass_rate": round(stats["passed"] / stats["total"], 4) if stats["total"] else 0.0,
        }

    return {
        "total": total,
        "passed": passed,
        "failed": total - passed,
        "pass_rate": round(passed / total, 4) if total else 0.0,
        "avg_searches": round(total_searches / total, 2) if total else 0.0,
        "avg_llm_calls": round(total_llm_calls / total, 2) if total else 0.0,
        "avg_duration_ms": int(round(total_duration_ms / total)) if total else 0,
        "total_duration_ms": total_duration_ms,
        "avg_total_tokens": int(round(total_tokens / total)) if total else 0,
        "failure_distribution": failure_distribution,
        "by_category": by_category,
    }


def select_cases(cases: list[dict], ids=None, limit=None) -> list[dict]:
    """按 --case / --limit 选出要跑的案例，保持考卷里的顺序。"""
    selected = list(cases)
    if ids:
        wanted: list[str] = []
        for item in ids:
            wanted.extend(part.strip() for part in str(item).split(",") if part.strip())
        known = {case["id"] for case in cases}
        unknown = [case_id for case_id in wanted if case_id not in known]
        if unknown:
            raise ValueError(f"不认识的案例 id：{', '.join(unknown)}")
        wanted_set = set(wanted)
        selected = [case for case in cases if case["id"] in wanted_set]
    if limit is not None:
        if limit <= 0:
            raise ValueError("--limit 必须是正整数")
        selected = selected[:limit]
    if not selected:
        raise ValueError("没有选中任何案例，请检查 --case / --limit")
    return selected


def format_result_line(index: int, total: int, result: dict) -> str:
    metrics = result.get("metrics") or {}
    if result.get("passed"):
        status = "通过"
    else:
        label = result.get("failure_label") or result.get("failure_type") or "未通过"
        reasons = "、".join(check["name"] for check in result.get("failed_checks") or [])
        status = f"未通过（{label}：{reasons}）" if reasons else f"未通过（{label}）"
    return (
        f"[{index}/{total}] {result.get('id', '?')} {status} | "
        f"搜索 {metrics.get('successful_searches', 0)} 次 | "
        f"模型 {metrics.get('llm_calls', 0)} 次 | "
        f"{metrics.get('duration_ms', 0)} ms"
    )


def format_summary(summary: dict) -> str:
    lines = [
        f"评测完成：{summary['total']} 条，通过 {summary['passed']} 条，失败 {summary['failed']} 条，"
        f"通过率 {summary['pass_rate'] * 100:.1f}%",
        f"平均成功搜索：{summary['avg_searches']:.2f} 次/条 | 平均模型调用：{summary['avg_llm_calls']:.2f} 次/条",
        f"平均耗时：{summary['avg_duration_ms'] / 1000:.2f} 秒/条 | 平均 tokens：{summary['avg_total_tokens']}",
    ]
    if summary["failure_distribution"]:
        lines.append("失败分布：")
        for item in summary["failure_distribution"]:
            lines.append(f"  - {item['label']}（{item['type']}）：{item['count']} 条")
    else:
        lines.append("失败分布：无")
    lines.append("分场景通过：")
    for category, stats in summary["by_category"].items():
        lines.append(f"  - {category}：{stats['passed']}/{stats['total']}")
    return "\n".join(lines)


def format_failed(results: list[dict]) -> str:
    failed = [result for result in results if not result.get("passed")]
    if not failed:
        return "未通过案例：无"
    lines = ["未通过案例："]
    for result in failed:
        label = result.get("failure_label") or result.get("failure_type") or "未通过"
        reasons = "；".join(
            f"{check['name']}（{check['detail']}）" if check.get("detail") else check["name"]
            for check in result.get("failed_checks") or []
        )
        suffix = f"：{reasons}" if reasons else ""
        lines.append(f"  - {result.get('id', '?')}（{result.get('category', '')}）{label}{suffix}")
    return "\n".join(lines)


def save_report(report: dict, path=None) -> Path:
    if path is None:
        path = REPORTS_DIR / f"eval_{datetime.now():%Y%m%d_%H%M%S}.json"
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="批量运行评测集，输出通过率、平均搜索次数、耗时与失败分布"
    )
    parser.add_argument(
        "--case", action="append", default=[],
        help="只跑指定 id；可重复传，或写成 a,b",
    )
    parser.add_argument("--limit", type=int, default=None, help="只跑前 N 条（冒烟用）")
    parser.add_argument(
        "--output", default=None,
        help="报告保存路径；默认 evals/reports/eval_<时间>.json",
    )
    return parser.parse_args(argv)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def main(argv=None, runner=None) -> int:
    args = parse_args(argv)
    try:
        all_cases = load_cases()
        selected = select_cases(all_cases, ids=args.case, limit=args.limit)
    except ValueError as exc:
        print(f"错误：{exc}")
        return 2

    started_at = _now_iso()
    print(f"开始评测：共 {len(selected)} 条（真实调用模型与搜索，会消耗少量额度）")

    def on_result(index: int, total: int, result: dict) -> None:
        print(format_result_line(index, total, result), flush=True)

    results = run_all(selected, runner=runner, on_result=on_result)
    finished_at = _now_iso()
    summary = build_summary(results)
    report = {
        "version": 1,
        "started_at": started_at,
        "finished_at": finished_at,
        "selection": {"case": args.case, "limit": args.limit},
        "summary": summary,
        "results": results,
    }
    saved_path = save_report(report, args.output)

    print()
    print(format_summary(summary))
    print(format_failed(results))
    print(f"报告已保存：{saved_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

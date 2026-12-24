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
from evals.mcp_fakes import PoisonedToolbox, UnavailableToolbox  # noqa: E402
from evals.scoring import (  # noqa: E402
    EFFICIENCY_BUDGET,
    EFFICIENCY_LABELS,
    FAILURE_LABELS,
    load_eval_set,
    score_case,
)

REPORTS_DIR = Path(__file__).with_name("reports")


def build_toolbox(mode: str, toolbox_factory=None):
    """按考卷的 mcp_mode 造工具箱：real 用真实 MCPToolbox，off 不传，另两种用离线假对象。"""
    if mode in ("", "off"):
        return None
    if mode == "unavailable":
        return UnavailableToolbox()
    if mode == "poisoned":
        return PoisonedToolbox()
    factory = toolbox_factory
    if factory is None:
        try:
            from mcp_client import MCPToolbox
        except Exception:
            return None
        factory = MCPToolbox
    try:
        return factory()
    except Exception:
        return None


def resolve_mcp_mode(case: dict, default_mode: str = "real", no_mcp: bool = False) -> str:
    """案例自己的 mcp_mode 优先（auto 跟随命令行默认值）；--no-mcp 只关掉真实地图。"""
    mode = str(case.get("mcp_mode") or "auto")
    if mode == "auto":
        mode = default_mode or "real"
    if no_mcp and mode == "real":
        mode = "off"
    return mode


def make_runner(
    default_mode: str = "real",
    no_mcp: bool = False,
    agent_runner=None,
    toolbox_factory=None,
):
    """返回“按案例 mcp_mode 选工具箱”的 runner；测试可注入假 agent_runner / 假工具箱工厂。"""
    run = agent_runner or run_agent

    def runner(case: dict) -> tuple[str, list[dict]]:
        mode = resolve_mcp_mode(case, default_mode=default_mode, no_mcp=no_mcp)
        toolbox = build_toolbox(mode, toolbox_factory=toolbox_factory)
        return run(
            case["messages"],
            city=case["city"],
            area=case.get("area") or "",
            toolbox=toolbox,
        )

    return runner


def _default_runner(case: dict) -> tuple[str, list[dict]]:
    """默认真实跑法：和线上 app.py 一样，每轮问答建一个真实 MCPToolbox。"""
    return make_runner(default_mode="real")(case)


def run_case(case: dict, runner=None) -> dict:
    """跑一条案例并打分；任何异常都落成结果，不中断整场评测。"""
    runner = runner or _default_runner
    error = None
    trace: list[dict] = []
    answer = ""
    try:
        answer, trace = runner(case)
    except AgentError as exc:
        error = exc.__class__.__name__  # 保留子类名（如 SearchUnavailableError），方便失败分类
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
    """把逐条结果汇总成成绩单：通过率、效率达标率、平均指标、失败分布、分场景通过。

    通过率只反映“做对没”；效率达标率单独按预算统计（搜索轮次/成功搜索次数/耗时），
    两者互不混算。
    """
    total = len(results)
    passed = sum(1 for result in results if result.get("passed"))
    metrics = [result.get("metrics") or {} for result in results]

    total_searches = sum(int(item.get("successful_searches") or 0) for item in metrics)
    total_rounds = sum(int(item.get("search_rounds") or 0) for item in metrics)
    total_llm_calls = sum(int(item.get("llm_calls") or 0) for item in metrics)
    total_mcp_calls = sum(int(item.get("mcp_calls") or 0) for item in metrics)
    total_duration_ms = sum(int(item.get("duration_ms") or 0) for item in metrics)
    total_tokens = sum(int(item.get("total_tokens") or 0) for item in metrics)

    efficient = sum(1 for result in results if (result.get("efficiency") or {}).get("ok"))
    violation_counts: Counter = Counter()
    for result in results:
        for violation in (result.get("efficiency") or {}).get("violations") or []:
            violation_counts[violation.get("name") or "unknown"] += 1
    efficiency_violations = [
        {
            "name": name,
            "label": EFFICIENCY_LABELS.get(name, "其他超预算"),
            "count": count,
        }
        for name, count in violation_counts.most_common()
    ]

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
        "efficiency": {
            "budget": dict(EFFICIENCY_BUDGET),
            "ok": efficient,
            "total": total,
            "rate": round(efficient / total, 4) if total else 0.0,
            "violations": efficiency_violations,
        },
        "avg_searches": round(total_searches / total, 2) if total else 0.0,
        "avg_search_rounds": round(total_rounds / total, 2) if total else 0.0,
        "avg_llm_calls": round(total_llm_calls / total, 2) if total else 0.0,
        "avg_mcp_calls": round(total_mcp_calls / total, 2) if total else 0.0,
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
    efficiency = result.get("efficiency") or {}
    efficiency_text = "效率达标" if efficiency.get("ok") else "效率超预算"
    return (
        f"[{index}/{total}] {result.get('id', '?')} {status} | "
        f"搜索 {metrics.get('successful_searches', 0)} 次·{metrics.get('search_rounds', 0)} 轮 | "
        f"模型 {metrics.get('llm_calls', 0)} 次 | "
        f"{metrics.get('duration_ms', 0)} ms | {efficiency_text}"
    )


def format_summary(summary: dict) -> str:
    efficiency = summary.get("efficiency") or {}
    budget = efficiency.get("budget") or EFFICIENCY_BUDGET
    lines = [
        f"评测完成：{summary['total']} 条，通过 {summary['passed']} 条，失败 {summary['failed']} 条，"
        f"通过率 {summary['pass_rate'] * 100:.1f}%",
        f"效率达标：{efficiency.get('ok', 0)} 条，未达标 {summary['total'] - efficiency.get('ok', 0)} 条，"
        f"达标率 {efficiency.get('rate', 0.0) * 100:.1f}%"
        f"（预算：≤{budget['max_search_rounds']} 轮搜索、"
        f"≤{budget['max_searches']} 次成功搜索、"
        f"≤{budget['max_duration_ms'] / 1000:.0f} 秒）",
        f"平均成功搜索：{summary['avg_searches']:.2f} 次/条 | "
        f"平均搜索轮次：{summary['avg_search_rounds']:.2f} 轮/条 | "
        f"平均模型调用：{summary['avg_llm_calls']:.2f} 次/条 | "
        f"平均地图调用：{summary.get('avg_mcp_calls', 0.0):.2f} 次/条",
        f"平均耗时：{summary['avg_duration_ms'] / 1000:.2f} 秒/条 | 平均 tokens：{summary['avg_total_tokens']}",
    ]
    violations = efficiency.get("violations") or []
    if violations:
        lines.append("效率超预算分布：")
        for item in violations:
            lines.append(f"  - {item['label']}（{item['name']}）：{item['count']} 条")
    else:
        lines.append("效率超预算分布：无")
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


def format_efficiency(results: list[dict]) -> str:
    """列出效率超预算的案例，方便看清慢在哪。"""
    over = [result for result in results if not (result.get("efficiency") or {}).get("ok")]
    if not over:
        return "效率未达标案例：无"
    lines = ["效率未达标案例："]
    for result in over:
        efficiency = result.get("efficiency") or {}
        reasons = "；".join(
            violation.get("detail") or violation.get("name") or ""
            for violation in efficiency.get("violations") or []
        )
        suffix = f"：{reasons}" if reasons else ""
        lines.append(f"  - {result.get('id', '?')}（{result.get('category', '')}）{suffix}")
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
    parser.add_argument(
        "--no-mcp", action="store_true",
        help="关掉真实高德 MCP 工具箱（退回纯 web_search，用于和旧模式对照）；"
             "考卷里 mcp_mode=unavailable/poisoned 的场景假工具箱不受影响",
    )
    return parser.parse_args(argv)


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def main(argv=None, runner=None) -> int:
    args = parse_args(argv)
    try:
        cases_version, all_cases = load_eval_set()
        selected = select_cases(all_cases, ids=args.case, limit=args.limit)
    except ValueError as exc:
        print(f"错误：{exc}")
        return 2

    started_at = _now_iso()
    default_mode = "off" if args.no_mcp else "real"
    active_runner = runner or make_runner(default_mode=default_mode, no_mcp=args.no_mcp)
    print(
        f"开始评测：共 {len(selected)} 条（真实调用模型、搜索与高德 MCP，会消耗少量额度；"
        f"地图模式：{'关闭（--no-mcp）' if args.no_mcp else '默认开启'}）"
    )

    def on_result(index: int, total: int, result: dict) -> None:
        print(format_result_line(index, total, result), flush=True)

    results = run_all(selected, runner=active_runner, on_result=on_result)
    finished_at = _now_iso()
    summary = build_summary(results)
    report = {
        "version": 2,
        "cases_version": cases_version,
        "mcp_default": default_mode,
        "started_at": started_at,
        "finished_at": finished_at,
        "selection": {"case": args.case, "limit": args.limit},
        "summary": summary,
        "results": results,
    }
    saved_path = save_report(report, args.output)

    print()
    print(format_summary(summary))
    print(format_efficiency(results))
    print(format_failed(results))
    print(f"报告已保存：{saved_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

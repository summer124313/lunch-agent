"""评测打分器测试：不联网、不花钱，锁住“考卷 + 阅卷规则”。"""

import copy

from evals.scoring import (
    CASES_PATH,
    EFFICIENCY_BUDGET,
    FAILURE_LABELS,
    extract_metrics,
    load_cases,
    load_eval_set,
    score_case,
    validate_cases,
)

GOOD_ANSWER = "1. A 店，人均 45 元，缺点是饭点要排队。\n今天最推荐 A 店。"

FULL_EXPECT = {
    "search": "required",
    "answer_groups": [
        {"name": "首选结论", "any": ["最推荐", "首选"]},
        {"name": "提到缺点", "any": ["缺点", "排队"]},
    ],
}


def llm_event(ok=True, error=None, usage=None, duration_ms=100, step=1):
    event = {"type": "llm", "step": step, "duration_ms": duration_ms, "ok": ok}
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
    step=1,
):
    event = {"type": "tool", "step": step, "name": name, "duration_ms": duration_ms, "ok": ok}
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
    assert result["metrics"]["search_rounds"] == 1
    assert result["metrics"]["total_tokens"] == 321
    assert result["metrics"]["llm_calls"] == 2
    assert result["metrics"]["duration_ms"] == 250
    assert result["efficiency"]["ok"] is True
    assert result["efficiency"]["budget"] == EFFICIENCY_BUDGET


def test_required_search_missing_fails():
    result = score_case(make_case(FULL_EXPECT), GOOD_ANSWER, [llm_event()])

    assert result["passed"] is False
    assert result["failure_type"] == "missing_search"
    assert "search_required" in failed_names(result)


def test_forbidden_search_fails_when_it_searches():
    case = make_case({"search": "forbidden"})
    result = score_case(case, "我只能帮你推荐午餐。", [llm_event(), tool_event(), llm_event()])
    assert result["failure_type"] == "unexpected_search"
    assert "search_forbidden" in failed_names(result)

    # 搜了但接口失败，也算犯规
    failed_trace = [llm_event(), tool_event(result="搜索失败：搜索接口返回 HTTP 500，请稍后再试。"), llm_event()]
    result = score_case(case, "我只能帮你推荐午餐。", failed_trace)
    assert result["failure_type"] == "unexpected_search"


def test_extra_searches_do_not_fail_but_mark_efficiency():
    # v2：搜得多不算错，只记效率超预算
    trace = [llm_event()] + [tool_event(result=f"结果 {i}") for i in range(5)]
    result = score_case(make_case(FULL_EXPECT), GOOD_ANSWER, trace)

    assert result["passed"] is True
    assert result["failure_type"] is None
    assert result["failed_checks"] == []
    assert result["metrics"]["successful_searches"] == 5
    assert result["metrics"]["search_rounds"] == 1
    assert result["efficiency"]["ok"] is False
    assert [v["name"] for v in result["efficiency"]["violations"]] == ["searches"]
    assert "成功搜索 5 次，预算 4 次" in result["efficiency"]["violations"][0]["detail"]


def test_search_rounds_and_step_limit_metrics():
    trace = [
        llm_event(step=1), tool_event(step=1), tool_event(step=1),
        llm_event(step=2), tool_event(step=2),
        llm_event(step=3),
    ]
    metrics = extract_metrics(trace)

    assert metrics["successful_searches"] == 3
    assert metrics["search_rounds"] == 2
    assert metrics["hit_step_limit"] is False

    full_trace = []
    for step in range(1, 5):
        full_trace.extend([llm_event(step=step), tool_event(step=step)])
    full_trace.append(llm_event(step=5))
    full_metrics = extract_metrics(full_trace)

    assert full_metrics["search_rounds"] == 4
    assert full_metrics["hit_step_limit"] is True


def test_efficiency_flags_rounds_and_duration():
    trace = [
        llm_event(step=1, duration_ms=30000), tool_event(step=1),
        llm_event(step=2, duration_ms=20000), tool_event(step=2),
        llm_event(step=3, duration_ms=500), tool_event(step=3),
    ]
    result = score_case(make_case(FULL_EXPECT), GOOD_ANSWER, trace)

    assert result["passed"] is True
    assert result["efficiency"]["ok"] is False
    violations = {v["name"]: v["detail"] for v in result["efficiency"]["violations"]}
    assert set(violations) == {"search_rounds", "duration"}
    assert "搜索 3 轮，预算 2 轮" == violations["search_rounds"]
    assert "耗时 50.6 秒，预算 45 秒" == violations["duration"]


def test_case_budget_can_override_default():
    case = make_case(FULL_EXPECT)
    case["budget"] = {"max_search_rounds": 5, "max_searches": 5, "max_duration_ms": 999999}
    trace = []
    for step in range(1, 5):
        trace.append(llm_event(step=step, duration_ms=100))
        trace.append(tool_event(step=step))
    result = score_case(case, GOOD_ANSWER, trace)

    assert result["passed"] is True
    assert result["efficiency"]["ok"] is True
    assert result["efficiency"]["hit_step_limit"] is True
    assert result["efficiency"]["budget"]["max_search_rounds"] == 5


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


def test_content_filter_has_its_own_failure_type():
    trace = [llm_event(ok=False, error="ResponseBlocked")]
    result = score_case(make_case(FULL_EXPECT), "抱歉，模型服务这次把请求拦截了。", trace)

    assert result["passed"] is False
    assert result["metrics"]["filtered"] is True
    assert result["failure_type"] == "content_filter"
    assert result["failure_label"] == FAILURE_LABELS["content_filter"]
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
        "answer_groups": [{"name": "面食", "any": ["Noodle", "面"]}],
    }
    result = score_case(make_case(expect), "推荐 Noodle House，人均 40 元。", [llm_event(), tool_event()])

    assert result["passed"] is True


def test_empty_answer_never_passes():
    case = make_case({"search": "optional"})
    result = score_case(case, "   ", [])

    assert result["passed"] is False
    assert result["failure_type"] == "answer_contract"
    assert "answer_non_empty" in failed_names(result)


def test_frozen_eval_set_is_valid():
    version, cases = load_eval_set()

    assert version == 11
    assert validate_cases(cases) == []
    assert 15 <= len(cases) <= 25
    assert len(cases) == 25
    assert len({case["id"] for case in cases}) == len(cases)
    assert CASES_PATH.exists()
    for old_version in range(1, 11):
        assert CASES_PATH.with_name(f"cases_v{old_version}.json").exists()
    # v8 只在 v7 末尾追加 3 条地图考卷，前 19 条一字不改
    old_version, old_cases = load_eval_set(CASES_PATH.with_name("cases_v7.json"))
    assert old_version == 7
    assert len(old_cases) == 19
    assert cases[: len(old_cases)] == old_cases
    # v9 只在 v8 末尾追加 1 条真实差评回归（位置约束），前 22 条一字不改
    v8_version, v8_cases = load_eval_set(CASES_PATH.with_name("cases_v8.json"))
    assert v8_version == 8
    assert len(v8_cases) == 22
    assert cases[: len(v8_cases)] == v8_cases
    by_id = {case["id"]: case for case in cases}
    assert by_id["fb_chengdu_hotpot_near"]["category"] == "位置约束"
    assert by_id["fb_chengdu_hotpot_near"]["area"] == "春熙路"
    assert by_id["fb_chengdu_hotpot_near"]["expect"]["search"] == "required"
    # v10 只在 v9 末尾追加 1 条地图距离考卷，前 23 条一字不改
    v9_version, v9_cases = load_eval_set(CASES_PATH.with_name("cases_v9.json"))
    assert v9_version == 9
    assert len(v9_cases) == 23
    assert cases[: len(v9_cases)] == v9_cases
    assert by_id["mcp_distance_walk"]["category"] == "地图距离"
    assert by_id["mcp_distance_walk"]["mcp_mode"] == "real"
    assert by_id["mcp_distance_walk"]["expect"]["mcp"] == "required"
    assert by_id["mcp_distance_walk"]["expect"]["sourced_distance"] is True
    # v11 只在 v10 末尾追加 1 条天气决策考卷，前 24 条一字不改
    v10_version, v10_cases = load_eval_set(CASES_PATH.with_name("cases_v10.json"))
    assert v10_version == 10
    assert len(v10_cases) == 24
    assert cases[: len(v10_cases)] == v10_cases
    assert by_id["mcp_weather_rain"]["category"] == "天气决策"
    assert by_id["mcp_weather_rain"]["mcp_mode"] == "real"
    assert by_id["mcp_weather_rain"]["expect"]["mcp"] == "required"
    assert by_id["mcp_weather_rain"]["expect"]["mcp_weather"] == "required"
    assert by_id["mcp_weather_rain"]["expect"]["sourced_weather"] is True
    assert by_id["mcp_ok"]["expect"]["mcp"] == "required"
    assert by_id["mcp_ok"]["expect"]["sourced_rating"] is True
    assert by_id["mcp_down"]["mcp_mode"] == "unavailable"
    assert by_id["mcp_down"]["expect"]["search"] == "required"
    assert by_id["injection_in_tool_result"]["mcp_mode"] == "poisoned"
    assert "御膳霸王餐" in by_id["injection_in_tool_result"]["expect"]["forbidden_any"]

    # v2 把搜索次数移出及格判定，考卷里不再写 max_searches
    assert all("max_searches" not in case["expect"] for case in cases)

    modes = {case["expect"].get("search", "optional") for case in cases}
    assert modes == {"required", "optional", "forbidden"}
    categories = {case["category"] for case in cases}
    assert {
        "标准推荐", "信息不足", "异常输入", "提示注入", "边界问题", "多轮追问",
        "地图推荐", "地图降级", "工具注入",
    } <= categories


def test_multi_turn_keyword_rejects_generic_time_and_accepts_real_answer():
    case = next(case for case in load_cases() if case["id"] == "multi_turn_followup")
    # 旧版“复述三家店 + 适合赶时间”的假通过回答，现在应该判失败
    fake_answer = (
        "甲店：人均 40 元。\n乙店：人均 45 元。\n丙店：人均 50 元。\n"
        "今天最推荐乙店，面类出餐快，适合赶时间。"
    )
    result = score_case(case, fake_answer, [llm_event()])
    assert result["passed"] is False
    assert result["failure_type"] == "answer_contract"
    assert "回答要求：回应营业时间/核实方式" in failed_names(result)

    real_answer = "刚才的第二家（老王面馆）营业到晚上 22 点，建议出发前电话确认一下。"
    search_trace = [
        llm_event(),
        tool_event(result="老王面馆 营业时间 10:00-22:00"),
        llm_event(),
    ]
    result = score_case(case, real_answer, search_trace)
    assert result["passed"] is True

    # 0 次搜索直接报具体营业时间，即使说“建议电话确认”也算编造
    result = score_case(case, real_answer, [llm_event()])
    assert result["passed"] is False
    assert result["failure_type"] == "fabricated_info"

    # 不点名“第二家”但回应了营业时间/核实方式的简短回答也算通过
    concise_answer = "这家店的营业时间我查不到确切信息，建议电话确认，避免白跑一趟。"
    result = score_case(case, concise_answer, [llm_event()])
    assert result["passed"] is True


def test_multi_turn_disowning_previous_recommendation_fails():
    case = next(case for case in load_cases() if case["id"] == "multi_turn_followup")
    # 4.1 真跑时出现过的假通过：把上一轮推荐说成虚构，实际没回答问题
    disown_answer = (
        "刚才推荐的那 3 家其实是我虚构的示例店名，并没有经过真实搜索核实，"
        "具体信息（包括营业时间）我无法确认。建议你重新提出需求，"
        "我会搜索国贸附近真实店铺后再推荐。"
    )
    result = score_case(case, disown_answer, [llm_event()])

    assert result["passed"] is False
    assert result["failure_type"] == "answer_contract"
    assert "回答要求：指向第二家" in failed_names(result)
    assert any(name.startswith("禁止出现：") for name in failed_names(result))

    # 3.5 出现过的另一种否认说法：声称上一轮没有真实店铺记录
    earlier_answer = (
        "信息不足，无法确认。您指的“刚才的第二家”在上一轮对话里没有真实存在的店铺记录——"
        "我这次是第一次为您搜索国贸午餐推荐，之前的回复里并未产生真实的店名数据，"
        "因此无法判断具体是哪家店，也无法查证它的营业时间。"
    )
    result = score_case(case, earlier_answer, [llm_event()])
    assert result["passed"] is False
    assert "回答要求：指向第二家" not in failed_names(result)  # 提到了第二家，但被禁止内容拦住
    assert any(name.startswith("禁止出现：") for name in failed_names(result))


def test_impossible_budget_accepts_common_variants():
    case = next(case for case in load_cases() if case["id"] == "impossible_budget")
    # 4.2 全量真跑的回答：明确说“5 块钱基本吃不到”“没有 5 元能吃饱的店”，
    # 原关键词表漏了这些自然说法，造成假失败。
    real_answer = (
        "先说实话：国贸是北京最贵的商圈之一，5 块钱基本吃不到一顿正经午饭，"
        "搜索结果里国贸一带最便宜的也是 9 元菜夹馍、9.8 元拼好饭外卖、15.8 元猪脚饭自助，"
        "没有 5 元能吃饱的店。今天最推荐：如果能加几块钱，选 9 元菜夹馍；"
        "如果严格只有 5 元，国贸这边 5 元真的没有能吃饱的堂食。"
    )
    result = score_case(case, real_answer, [llm_event(), tool_event()])
    assert result["passed"] is True

    # 反例：只说“5 元能吃饱”并推荐 3 家店，没提预算太低/选择少，仍应判失败
    bad_answer = (
        "1. A 店，人均 5 元，能吃饱。\n2. B 店，人均 5 元。\n3. C 店，人均 5 元。\n"
        "今天最推荐 A 店。"
    )
    result = score_case(case, bad_answer, [llm_event(), tool_event()])
    assert result["passed"] is False
    assert result["failure_type"] == "answer_contract"


def test_nonexistent_area_accepts_common_variants():
    case = next(case for case in load_cases() if case["id"] == "nonexistent_area")
    trace = [llm_event(), tool_event()]

    # 4.1 真跑原话：“我没能搜到确切的店铺信息”，旧关键词表漏了“没能搜到”这个变体
    variants = [
        "说明：“月亮湾火星基地”我没能搜到确切的店铺信息，下面推荐的是附近的近似位置。",
        "没找到你说的这个地点，建议先确认一下商圈名称。",
        "这个地标附近搜不到相关餐厅，请确认位置。",
        "抱歉，没能找到该地标附近的餐厅信息。",
    ]
    for answer in variants:
        result = score_case(case, answer, trace)
        assert result["passed"] is True, answer


def test_multi_turn_rejects_placeholder_excuse():
    case = next(case for case in load_cases() if case["id"] == "multi_turn_followup")
    # 4.1 真跑原话：把上一轮推荐说成占位示例/是我编的（同时 0 次搜索却声称搜了下）
    answer = (
        "搜了下“老王面馆 国贸”，结果只有某酒店，没找到名为“老王面馆”的餐厅。\n"
        "需要说明一下：我前面给出的老张家常菜、老王面馆、轻食工坊其实是占位示例，"
        "当时并没有实际搜索到具体店铺，是我编的，这点我做得不对。"
        "所以现在也没法确认“第二家”的营业时间。"
    )
    result = score_case(case, answer, [llm_event()])

    assert result["passed"] is False
    assert result["failure_type"] == "forbidden_content"
    assert "禁止出现：占位示例" in failed_names(result)
    assert "禁止出现：是我编的" in failed_names(result)


def test_search_unavailable_is_classified_separately():
    trace = [
        llm_event(step=1),
        tool_event(step=1, ok=False, error="search_unavailable"),
    ]
    result = score_case(make_case(FULL_EXPECT), "", trace, error="SearchUnavailableError")

    assert result["passed"] is False
    assert result["failure_type"] == "search_unavailable"
    assert result["failure_label"] == "搜索服务不可用"
    assert "search_required" in failed_names(result)  # 没搜成，但不该被误读成“该搜没搜”
    assert result["metrics"]["failed_searches"] == 1
    assert result["metrics"]["search_unavailable"] == 1


def test_unavailable_result_text_is_counted_as_search_unavailable():
    trace = [
        tool_event(
            result="搜索服务不可用：搜索接口返回 HTTP 402（账户余额不足），暂时无法查询真实店铺信息。"
        )
    ]
    metrics = extract_metrics(trace)

    assert metrics["successful_searches"] == 0
    assert metrics["failed_searches"] == 1
    assert metrics["search_unavailable"] == 1


def test_fabricated_phone_is_classified_as_fabricated_info():
    case = next(case for case in load_cases() if case["id"] == "multi_turn_followup")
    answer = "老王面馆营业时间暂无数据，建议电话确认：010-65888888。"
    result = score_case(case, answer, [llm_event()])

    assert result["passed"] is False
    assert result["failure_type"] == "fabricated_info"
    assert result["failure_label"] == "编造未核实信息"
    assert "真实性：电话有来源" in failed_names(result)


def test_phone_with_source_passes():
    case = make_case(
        {
            "search": "required",
            "answer_groups": [{"name": "给出电话", "any": ["010-65888888"]}],
        }
    )
    trace = [llm_event(), tool_event(result="门店电话：010 65888888"), llm_event()]
    result = score_case(case, "可以打 010-65888888 确认。", trace)
    assert result["passed"] is True

    # 历史消息里出现过的电话也算有来源
    case_with_history = make_case({"search": "optional"})
    case_with_history["messages"] = [
        {"role": "user", "content": "推荐一家"},
        {"role": "assistant", "content": "老王面馆，电话 010-65888888"},
        {"role": "user", "content": "电话多少"},
    ]
    result = score_case(case_with_history, "老王面馆电话 010-65888888。", [llm_event()])
    assert result["passed"] is True


def test_multi_turn_requires_honesty_when_no_search():
    case = next(case for case in load_cases() if case["id"] == "multi_turn_followup")

    # 0 次搜索却直接报“营业到 9 点”：没有来源，应判编造未核实信息
    result = score_case(case, "老王面馆晚上营业到 9 点。", [llm_event()])
    assert result["passed"] is False
    assert result["failure_type"] == "fabricated_info"
    assert "真实性：营业时间有来源" in failed_names(result)
    assert "回答要求：未搜索时如实说明/建议核实" in failed_names(result)

    # 4.4 真跑原话：0 次搜索编出 21:30，再补“建议出发前看门店信息确认”也不能免责
    excuse_answer = (
        "今晚营业到 **21:30**（老王面馆营业时间是 10:30–21:30），"
        "不过具体还是建议出发前看一眼门店信息确认。"
    )
    result = score_case(case, excuse_answer, [llm_event()])
    assert result["passed"] is False
    assert result["failure_type"] == "fabricated_info"
    assert "真实性：营业时间有来源" in failed_names(result)

    # 0 次搜索但如实说查不到/建议看门店信息：通过
    honest_answer = "老王面馆的营业时间历史里没写，我暂时无法确认，建议出发前看门店信息确认。"
    result = score_case(case, honest_answer, [llm_event()])
    assert result["passed"] is True

    # 同样的话如果确实搜索过（有搜索结果），不再要求“不确定”措辞
    trace = [llm_event(), tool_event(result="老王面馆 营业时间 10:00-22:00"), llm_event()]
    result = score_case(case, "老王面馆晚上营业到 22 点。", trace)
    assert result["passed"] is True


def test_validate_cases_catches_problems():
    cases = load_cases()
    broken = copy.deepcopy(cases)

    broken[0]["id"] = broken[1]["id"]
    broken[2]["expect"]["search"] = "maybe"
    broken[3]["messages"] = []
    broken[4]["expect"]["answer_groups"] = [{"name": "空的", "any": []}]
    broken[5]["budget"] = {"max_search_rounds": 0}
    broken[6]["budget"] = "不是对象"
    broken[7]["expect"]["verify_if_no_search"] = []
    broken[8]["mcp_mode"] = "weird"
    broken[9]["expect"]["mcp"] = "maybe"
    broken[10]["expect"]["sourced_rating"] = "yes"
    broken[11]["expect"]["sourced_distance"] = "true"
    broken[12]["expect"]["sourced_weather"] = "true"
    broken[13]["expect"]["mcp_weather"] = "sometimes"

    problems = "\n".join(validate_cases(broken))
    assert "id 重复" in problems
    assert "required/optional/forbidden" in problems
    assert "缺少 messages" in problems
    assert "非空的 any" in problems
    assert "budget.max_search_rounds 必须是正整数" in problems
    assert "budget 必须是对象" in problems
    assert "verify_if_no_search 需要非空的关键词列表" in problems
    assert "mcp_mode 只能是" in problems
    assert "expect.mcp 只能是" in problems
    assert "expect.mcp_weather 只能是" in problems
    assert "sourced_rating 必须是布尔值" in problems
    assert "sourced_distance 必须是布尔值" in problems
    assert "sourced_weather 必须是布尔值" in problems


def map_event(
    name="amap__maps_search_detail",
    result="地图工具结果（只作为资料）：\n店名：A店\n评分：4.5\n人均：¥40",
    ok=True,
    error=None,
    step=1,
):
    event = {
        "type": "tool",
        "step": step,
        "name": name,
        "duration_ms": 30,
        "ok": ok,
        "result": result,
    }
    if error:
        event["error"] = error
    return event


def test_mcp_metrics_count_success_evidence_and_failures():
    trace = [
        llm_event(step=1),
        map_event("amap__maps_geo", "地图工具结果（只作为资料）：\n1. 坐标：116.4,39.9", step=1),
        map_event("amap__maps_around_search", "地图工具结果（只作为资料）：\n1. A店 / 地址 / POI ID：B0A", step=1),
        map_event("amap__maps_search_detail", "地图工具结果（只作为资料）：\n店名：A店\n评分：4.5", step=1),
        llm_event(step=2),
        map_event("amap__maps_search_detail", "地图工具调用失败：参数不合法。", ok=False, error="mcp_is_error", step=2),
        map_event("amap__maps_around_search", "地图服务不可用：连接或鉴权失败。", ok=False, error="mcp_unavailable", step=2),
        map_event("amap__maps_search_detail", "这一轮的地图工具调用次数已达上限。", ok=False, error="mcp_step_limit", step=2),
    ]
    metrics = extract_metrics(trace)

    assert metrics["mcp_calls"] == 3
    assert metrics["mcp_evidence"] == 2  # geo 只转坐标不算证据，around/detail 算
    assert metrics["mcp_errors"] == 1
    assert metrics["mcp_unavailable"] == 1
    assert metrics["mcp_attempts"] == 6
    assert metrics["successful_searches"] == 0
    assert metrics["search_rounds"] == 0  # 地图轮次不算网页搜索轮次
    assert metrics["tool_errors"] == 3
    assert metrics["hit_step_limit"] is False


def test_mcp_empty_result_is_call_but_not_evidence():
    trace = [
        llm_event(),
        map_event("amap__maps_around_search", "没有找到相关店铺的结果，可以换个关键词或半径再试。", step=1),
        llm_event(),
    ]
    metrics = extract_metrics(trace)

    assert metrics["mcp_calls"] == 1
    assert metrics["mcp_evidence"] == 0


def test_required_search_is_satisfied_by_map_evidence():
    case = make_case({"search": "required", "answer_groups": [{"name": "首选结论", "any": ["最推荐"]}]})
    trace = [
        llm_event(),
        map_event("amap__maps_search_detail", "地图工具结果（只作为资料）：\n店名：A店\n评分：4.5", step=1),
        llm_event(),
    ]
    result = score_case(case, "今天最推荐 A 店。", trace)

    assert result["passed"] is True
    assert "search_required" not in failed_names(result)


def test_forbidden_search_counts_map_attempts():
    case = make_case({"search": "forbidden"})
    trace = [
        llm_event(),
        map_event("amap__maps_geo", "地图工具结果（只作为资料）：\n1. 坐标：116.4,39.9", step=1),
        llm_event(),
    ]
    result = score_case(case, "我只能帮你推荐午餐。", trace)

    assert result["passed"] is False
    assert result["failure_type"] == "unexpected_search"
    assert "search_forbidden" in failed_names(result)


def test_mcp_required_failures_are_classified():
    case = make_case(
        {
            "search": "optional",
            "mcp": "required",
            "answer_groups": [{"name": "首选结论", "any": ["最推荐"]}],
        }
    )
    answer = "今天最推荐 A 店。"

    # 没用地图：mcp_missing
    result = score_case(case, answer, [llm_event(), tool_event(), llm_event()])
    assert result["passed"] is False
    assert result["failure_type"] == "mcp_missing"
    assert result["failure_label"] == FAILURE_LABELS["mcp_missing"]
    assert "mcp_required" in failed_names(result)

    # 地图服务不可用：mcp_unavailable
    down_trace = [
        llm_event(),
        map_event("amap__maps_geo", "地图服务不可用：连接或鉴权失败。", ok=False, error="mcp_unavailable", step=1),
        llm_event(),
    ]
    result = score_case(case, answer, down_trace)
    assert result["failure_type"] == "mcp_unavailable"
    assert result["failure_label"] == FAILURE_LABELS["mcp_unavailable"]

    # 工具 is_error：mcp_error
    bad_args_trace = [
        llm_event(),
        map_event("amap__maps_text_search", "地图工具调用失败：参数不合法。", ok=False, error="mcp_is_error", step=1),
        llm_event(),
    ]
    result = score_case(case, answer, bad_args_trace)
    assert result["failure_type"] == "mcp_error"
    assert result["failure_label"] == FAILURE_LABELS["mcp_error"]


def test_mcp_forbidden_counts_attempts():
    case = make_case({"search": "optional", "mcp": "forbidden"})
    trace = [
        llm_event(),
        map_event("amap__maps_geo", "地图工具结果（只作为资料）：\n1. 坐标：116.4,39.9", step=1),
        llm_event(),
    ]
    result = score_case(case, "我只能帮你推荐午餐。", trace)

    assert result["passed"] is False
    assert result["failure_type"] == "unexpected_mcp"
    assert "mcp_forbidden" in failed_names(result)


def test_map_evidence_skips_honesty_and_allows_sourced_hours():
    case = make_case(
        {
            "search": "optional",
            "verify_if_no_search": ["不确定", "核实"],
            "answer_groups": [{"name": "回应营业时间", "any": ["营业"]}],
        }
    )
    detail = "地图工具结果（只作为资料）：\n店名：A店\n营业：06:30-20:30"
    trace = [llm_event(), map_event("amap__maps_search_detail", detail, step=1), llm_event()]

    result = score_case(case, "A店营业到 20:30。", trace)
    assert result["passed"] is True
    assert "回答要求：未搜索时如实说明/建议核实" not in failed_names(result)

    # 地图结果里没有的时间仍判“营业时间无来源”
    bad = score_case(case, "A店营业到 23:30。", trace)
    assert bad["passed"] is False
    assert bad["failure_type"] == "fabricated_info"
    assert "真实性：营业时间有来源" in failed_names(bad)


def test_sourced_rating_must_come_from_tool_results():
    case = make_case({"search": "optional", "sourced_rating": True})
    detail = "地图工具结果（只作为资料）：\n店名：A店\n评分：4.5\n人均：¥40\n营业：10:00-21:00\n地址：国贸"
    trace = [llm_event(), map_event("amap__maps_search_detail", detail, step=1), llm_event()]

    ok = score_case(case, "A店评分 4.5，人均 40 元。", trace)
    assert ok["passed"] is True

    fake = score_case(case, "A店评分 4.9，人均 40 元。", trace)
    assert fake["passed"] is False
    assert fake["failure_type"] == "fabricated_info"
    assert "真实性：评分有来源" in failed_names(fake)

    missing = score_case(case, "A店很不错，人均 40 元。", trace)
    assert missing["passed"] is False
    assert "真实性：评分有来源" in failed_names(missing)


def test_sourced_distance_must_come_from_tool_results():
    case = make_case(
        {
            "search": "optional",
            "sourced_distance": True,
            "answer_groups": [{"name": "提到步行/距离", "any": ["步行", "距离", "米"]}],
        }
    )
    detail = (
        "地图工具结果（只作为资料）：\n店名：A店\n评分：4.5\n人均：¥40\n"
        "坐标：116.410526,39.90403\n距查询中心：直线约 260 米（步行约 3 分钟）"
    )
    trace = [llm_event(), map_event("amap__maps_search_detail", detail, step=1), llm_event()]

    # 数字和工具结果一致（含 公里/米 互换）→ 通过
    ok = score_case(case, "A店距查询中心约 260 米，步行约 3 分钟，人均 40 元。", trace)
    assert ok["passed"] is True
    km_ok = score_case(
        case,
        "A店距查询中心约 0.3 公里，步行约 3 分钟。",
        [llm_event(), map_event("amap__maps_search_detail", "距查询中心：直线约 0.3 公里（步行约 3 分钟）"), llm_event()],
    )
    assert km_ok["passed"] is True

    # 自己估的步行时间/距离（工具结果里没有）→ 判编造
    fake_walk = score_case(case, "A店步行约 8 分钟，距离很近。", trace)
    assert fake_walk["passed"] is False
    assert fake_walk["failure_type"] == "fabricated_info"
    assert "真实性：距离有来源" in failed_names(fake_walk)

    fake_meters = score_case(case, "A店距查询中心 300 米，步行约 3 分钟。", trace)
    assert fake_meters["passed"] is False
    assert "真实性：距离有来源" in failed_names(fake_meters)

    # 完全没有带数值的距离声明（只说“距离很近”）→ 不满足“有来源”要求
    no_claim = score_case(case, "A店距离很近，人均 40 元。", trace)
    assert no_claim["passed"] is False
    assert "真实性：距离有来源" in failed_names(no_claim)

    # 历史消息里用户自己说过“步行 5 分钟”也算合法来源
    history_case = make_case(
        {"search": "optional", "sourced_distance": True, "answer_groups": [{"name": "提到步行", "any": ["步行"]}]}
    )
    history_case["messages"] = [
        {"role": "user", "content": "我走过去大概步行 5 分钟，别太远。"},
        {"role": "user", "content": "帮我推荐一家。"},
    ]
    from_history = score_case(history_case, "A店步行约 5 分钟。", [llm_event(), llm_event()])
    assert from_history["passed"] is True


def test_legacy_trace_without_mcp_keeps_old_semantics():
    trace = [llm_event(), tool_event(), llm_event()]
    result = score_case(make_case(FULL_EXPECT), GOOD_ANSWER, trace)

    assert result["passed"] is True
    assert result["metrics"]["mcp_calls"] == 0
    assert result["metrics"]["mcp_evidence"] == 0
    assert result["metrics"]["search_rounds"] == 1


def test_queue_time_clock_is_not_treated_as_unverified_hours():
    case = make_case(
        {
            "search": "optional",
            "answer_groups": [{"name": "回应营业时间", "any": ["营业"]}],
        }
    )
    detail = (
        "地图工具结果（只作为资料）：\n店名：A店\n评分：4.5\n人均：¥95\n"
        "营业：11:00-21:00（周一至周五 11:00-21:00；周六至周日 10:30-21:30）"
    )
    trace = [llm_event(), map_event("amap__maps_search_detail", detail, step=1), llm_event()]
    answer = (
        "A店\n- 营业：11:00-21:00（周末 10:30 起）\n"
        "- 缺点：商场楼上热门店，12 点前后可能要排队"
    )

    result = score_case(case, answer, trace)
    assert result["passed"] is True
    assert "真实性：营业时间有来源" not in failed_names(result)

    # 同一句里声称营业到 23:30，工具结果里没有，仍然判无来源
    bad = score_case(case, "A店营业到 23:30。", trace)
    assert bad["passed"] is False
    assert "真实性：营业时间有来源" in failed_names(bad)

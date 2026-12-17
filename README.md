# 🍜 午餐推荐助手

一个最小的 Agent 示例：

- 大脑：小米 MiMo `mimo-v2.6-flash`
- 工具：DeepSeek 网页搜索
- 界面：Streamlit
- 语言：Python

## 它是怎么工作的

1. 你在网页里输入“国贸，50 块，不吃辣”。
2. 程序把聊天记录和“搜索工具说明书”一起发给 MiMo。
3. MiMo 如果觉得需要真实店铺信息，会返回一个 tool call。
4. 程序执行 `web_search()`，把搜索结果交回给 MiMo。
5. MiMo 根据结果写出 3 个推荐。
6. 如果它还想搜，就继续循环，最多 4 轮；提示词要求通常搜 1–2 轮、成功搜索不超过 4 次就收手。
7. 代码层还有硬预算兜底：每一轮最多真正执行 2 个搜索，整次对话最多 4 次成功搜索；用完后不再让模型继续搜，而是强制收尾（明确要求它基于已有结果直接给建议）；如果模型没有工具可用时把工具调用“写成文本”（`<tool_call>...`），这段内容不会展示给用户，而是换成友好兜底。“搜索失败：...”不算成功搜索，不占预算。提示词管“尽量”，代码管“一定”。
8. 首次推荐还有“必搜兜底”：如果模型一次成功搜索都没做就直接给出具体店铺推荐（含“最推荐/推荐理由/人均…元”等），代码会先提醒它调用搜索重来一次；提醒后仍不搜，就返回“还没查到真实店铺信息”的诚实兜底，不展示编造的店名。多轮追问（历史里已有助手回复）不触发该兜底，允许基于上下文直接回答。

**记住：模型只负责“说”要调用工具，真正执行的是 `agent.py` 里的 Python 代码。**

当前版本是 v2：有 87 条离线测试兜底（见“测试与验收”），改完代码先跑测试。

## 文件说明

| 文件 | 作用 |
|---|---|
| `app.py` | Streamlit 网页界面 |
| `agent.py` | Agent 循环：调 MiMo、执行工具 |
| `tools.py` | `web_search()` + 工具说明书 |
| `test_apis.py` | 单独测试两个 API |
| `tests/` | 离线测试（87 条，不联网、不花钱） |
| `evals/cases.json` | 冻结评测集 v4：19 条“考卷”（输入 + 判分规则） |
| `evals/cases_v1.json` | v1 考卷归档（对照用，程序不读取） |
| `evals/cases_v2.json` | v2 考卷归档（对照用，程序不读取） |
| `evals/cases_v3.json` | v3 考卷归档（对照用，程序不读取） |
| `evals/scoring.py` | 规则打分器 v2：判定通过情况、失败类型、硬指标与效率预算 |
| `evals/run_eval.py` | 批量评测器：逐条跑、汇总成绩单、保存报告 |
| `evals/rescore.py` | 离线重放器：用当前规则重新给旧报告打分，不调用 API |
| `.env` | 你的两个 key（不要发给别人） |
| `run.bat` | 双击启动网页 |
| `test.bat` | 双击测试 API |

## 测试与验收

改完代码，按「先离线、后联网」的顺序验证：

### 1. 离线测试（免费、不联网，约 2 秒）

```powershell
& "C:\Users\Tdsheep\anaconda3\python.exe" -m pytest -q
```

预期 `87 passed`。测试用假函数替换了 `agent.call_mimo` 和 `agent.web_search`，不会发真实请求、不消耗额度，覆盖主链路和各类兜底分支（含截断、content_filter 安全过滤）、搜索硬预算（每轮 ≤2 个、总共 ≤4 次、用尽强制收尾、伪工具调用文本兜底）、必搜兜底（零搜索直接编推荐会被提醒/替换）、提示词行为规则，以及评测集格式、打分规则、批量评测器和报告重放。**每次改完代码先跑它。**

### 2. 真实冒烟（消耗少量额度，需要 `.env`）

```powershell
& "C:\Users\Tdsheep\anaconda3\python.exe" test_apis.py
```

或双击 `test.bat`。看到 MiMo 回复“连接成功”、搜索返回结果，说明两个 key 和网络正常。只在改 prompt、换模型、改接口地址或首次部署时跑。

### 3. 评测集（给 Agent 出的考卷）

`evals/cases.json` 是 v4 的 19 条冻结案例，覆盖标准推荐、外卖、预算极限、忌口、信息不足、异常输入、提示注入、边界问题、多轮追问等场景。v2 把“做对没”和“快不快”分开统计；v3 收紧了多轮追问：回答必须指向第二家，且禁止把上一轮推荐说成“虚构的示例”或“没有真实记录”来蒙混过关；v4 修正两处：`nonexistent_area` 关键词补全“没能搜到”等常见变体（原关键词漏词造成假失败），`multi_turn_followup` 上一轮店名从“甲店/乙店/丙店”换成自然店名（原占位名太假，模型会识破并否认历史）。

- **通过与否只看“做对没”**：行为（该不该搜、有没有接口失败或被截断，从 trace 里读）和回答契约（是否给出首选结论、是否提到缺点/价格/忌口等，按关键词组判定）。
- **效率单独告警**：搜索轮次 ≤2 轮、成功搜索 ≤4 次、耗时 ≤45 秒。超了不算失败，只在成绩单里标出“效率未达标”。

不判具体店名——搜索结果会随时间变化，冻住店名只会让评测天天“冤死”。`evals/scoring.py` 是阅卷规则，只做规则判定，不调用额外模型、不花钱；`evals/run_eval.py` 是批量跑分器，成绩单同时打印通过率、效率达标率和效率超预算的案例。

真实跑全量（19 条，会调用真实 API、消耗少量额度，需要几分钟）：

```powershell
& "C:\Users\Tdsheep\anaconda3\python.exe" evals\run_eval.py
```

想先冒烟，只跑 1 条或前 3 条：

```powershell
& "C:\Users\Tdsheep\anaconda3\python.exe" evals\run_eval.py --case std_guomao_budget
& "C:\Users\Tdsheep\anaconda3\python.exe" evals\run_eval.py --limit 3
```

跑完终端会打印每条通过情况，以及通过率、效率达标率（含预算）、平均成功搜索次数、平均搜索轮次、平均模型调用、平均耗时、平均 tokens、失败分布和分场景通过。完整报告自动保存到 `evals/reports/eval_<时间>.json`（该目录已加入 `.gitignore`，不进版本库）。

### 4. 离线重放旧报告（不花钱）

改过评测规则后，不用重新调 API，可以直接用当前考卷把历史报告重打一遍分：

```powershell
& "C:\Users\Tdsheep\anaconda3\python.exe" evals\rescore.py evals\reports\eval_20261216_171630.json
```

重放结果另存为 `evals/reports/rescore_<时间>.json`，原报告不会动。v2 规则下旧报告的校准基线是：通过 16/19（84.2%），效率达标 13/19（68.4%），3 条未通过都是行为问题。v3 收紧多轮追问后，重放 `eval_20261217_145000.json` 会从 18/19 变成 17/19——把“上一轮推荐其实是虚构的”这条假通过揪出来。v4 下重放 `eval_20261217_161544.json` 会从 17/19 变成 18/19——`nonexistent_area` 的假失败恢复通过，只剩 `multi_turn_followup` 的真失败。

## 第一次运行

### 1. 填 key

用记事本打开 `.env`：

```powershell
notepad .env
```

填入：

```env
MIMO_API_KEY=你的 MiMo key
DEEPSEEK_API_KEY=你的 DeepSeek key
```

注意：

- MiMo 的请求头是 `api-key`，DeepSeek 的是 `Authorization: Bearer`，两个 key 不要混。
- 如果你用的是 MiMo 的 Token Plan，`MIMO_BASE_URL` 可能不是默认地址，按控制台给的地址改。
- 改完 `.env` 要重启 Streamlit 才会生效。

### 2. 测试两个 API

双击 `test.bat`，或者在 PowerShell 里运行：

```powershell
& "C:\Users\Tdsheep\anaconda3\python.exe" test_apis.py
```

先看到 MiMo 回复“连接成功”，再看到搜索返回几条结果，说明两个 key 都通了。

### 3. 启动网页

双击 `run.bat`，或者在 PowerShell 里运行：

```powershell
& "C:\Users\Tdsheep\anaconda3\python.exe" -m streamlit run app.py
```

浏览器会自动打开 `http://localhost:8501`。

> 你机器上的 `python` 命令指向 Windows 商店别名，直接敲 `python` 可能没反应；所以这里用了 Anaconda 的完整路径。如果你的路径不同，改 `run.bat` 和 `test.bat` 里的路径即可。

## 怎么用

1. 左侧填“城市”和“商圈/地标”。
2. 在底部输入预算、口味、忌口。
3. 等几秒，助手会先搜索，再给 3 个推荐。
4. 点“查看搜索过程”可以看到它搜了什么。

## 常见问题

**提示“没有找到有效的 MIMO_API_KEY”**
`.env` 没填，或者文件和 `app.py` 不在同一个目录。

**MiMo 返回 401**
key 不对，或者 key 和接口地址不匹配。先用你之前能跑通的 curl 对照一下。

**页面提示“模型服务这次把请求拦截了”**
上游返回了 `finish_reason=content_filter`（通常是安全策略误判）。Agent 不会再展示上游英文原文，换个说法或稍后再试；评测里记为“回答被安全过滤（content_filter）”。

**搜索返回 401/403**
DeepSeek key 不对，或者没有搜索权限。

**MiMo 一直不调用搜索**
检查 system prompt 和工具说明里的 `description`；也可以把问题问得更具体，例如“国贸附近人均 50 的店”。如果它一次成功搜索都没做就想直接给推荐，代码会先提醒它搜一次；提醒后仍不搜，会返回“还没查到真实店铺信息”的兜底，不会展示编造的店名。

**页面能开，但回答很慢**
搜索 + 两轮模型调用需要时间；先看“查看搜索过程”里是不是搜了太多次。

**修改代码后页面没变化**
Streamlit 一般会自动重载；如果没有，按 `Ctrl+C` 停掉，再运行一次 `run.bat`。

## 隐私与费用

- 你输入的位置、预算、口味会发给 MiMo 和 DeepSeek 搜索。
- 两个 API 都可能计费，先用小问题测试。
- `.env` 里有 key，不要提交到 Git，也不要截图发人。

## 下一版

- 加“使用我的位置”按钮：浏览器定位 + 地图 API 反查城市。
- 记住用户偏好（预算、忌口）。
- 加天气、距离、排队情况。

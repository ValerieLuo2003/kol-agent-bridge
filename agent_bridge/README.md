# agent_bridge　品牌达人合作工作流

从本地 JSON 筛选达人，按行生成待审核的邀请计划，校验议价明细，并汇总平台已有的邀请回执。全程离线，只有报告和日志会写入本地。程序不发信、不提交报价、不修改平台数据。

## 运行与测试

使用 Python 3.10 或更高版本，只用标准库。实测环境为 Windows、Python 3.13.9。以下命令均从仓库根目录执行。

```powershell
python -X utf8 -B agent_bridge/agent_bridge.py
python -X utf8 -B -m unittest discover -s agent_bridge -v
```

第一条命令读取 [fixtures/fixtures.json](fixtures/fixtures.json)，生成 [report.md](report.md) 和 [errors.log](errors.log)，在仓库根目录同步写入相同内容。第二条运行 [单元与集成测试](test_agent_bridge.py)。`-X utf8` 指定 UTF-8 编码，`-B` 避免生成字节码缓存。

默认样例的实际控制台输出如下。

```text
decisions=20 errors=5 outputs=report.md,errors.log
```

20 条判断中包含 5 条预设异常，涵盖缺字段、损坏的 JSON、限流、认证失败和权限不足。程序会记录这些异常并继续处理。单条异常不改变退出码，整份输入文件不可读或无法解析时退出码为 1。

若要换一份输入或单独保存试验结果，可以指定文件和输出目录。指定 `--output-dir` 后仅写该目录。

```powershell
python -X utf8 -B agent_bridge/agent_bridge.py --fixtures agent_bridge/fixtures/fixtures.json --output-dir ./trial
```

## 按一次邀请读懂代码

打开 [agent_bridge.py](agent_bridge.py)，从样例请求 `S01` 和 `I01` 开始。`creators`、`projects`、`threads` 模拟平台可信记录，`requests` 是待处理请求，`receipts` 是已有批次的逐行回执，`mockHttp` 仅用来模拟 HTTP 异常。

### 1. 筛选达人

`filter_creators` 默认按 TikTok、Global、all、pro 筛选，数值上下限均包含端点。关键词模式对达人名称做不区分大小写的子串匹配。任何模式下都要求 `hasContact is True`，因此数字 1 和字符串 `"true"` 不能代替布尔值。

S01 筛选美国地区、粉丝量至少 10 万的达人。首版假设按平均播放量降序，同分保留输入顺序。结果依次为 `C05、C01、C02、C03、C06、C07`。C04 的播放量虽高，但缺少联系方式，必须排除。

### 2. 把筛选结果交给邀请计划

`run_workflow` 读取 I01 的 `fromScreen`，取出 S01 的结果，组装成第二题约定的 `projectId` 和 `creatorIds`。工具只接受这两个参数。`LocalPlatform` 根据 ID 找到平台记录，调用 `plan_invite_batch`。样例用不含实际地址的 `emailKey` 表示有效邮箱分组，同组即同邮箱，`null` 表示无有效邮箱。该字段仅在模拟平台内部用于去重。

同一次运行中，`requestId` 必须唯一。遇到重复编号时，程序在解析参数和调用工具前拒绝该次请求，并使同名筛选结果失效。引用失败或失效筛选的邀请请求会停止，换一个新编号重新筛选后可继续。

| 原行 | 达人 | 计划结果 | 判定依据 |
| ---: | --- | --- | --- |
| 1、2 | C05、C01 | `planned` | 可列入计划，等待品牌方核对 |
| 3 | C02 | `skipped/no_email` | 有联系方式，但无有效邮箱 |
| 4 | C03 | `duplicate/duplicate_email` | 与 C01 共用邮箱 |
| 5、6 | C06、C07 | `skipped/already_queued`、`skipped/already_sent` | P01 中已有邀请记录，本次跳过 |

先拒绝超过 1000 行的原始请求。两个集合分别记录达人 ID 和有效邮箱分组，重复 ID 标为 `duplicate_in_request`。若符合条件的不同邮箱超过 200 个，整批暂停，原本可计划的行均改为 `blocked/batch_limit_exceeded`，其他行保留各自原因。用户可以调整名单或拆批。

`plan_decisions` 按请求行号 `row` 归组，再核对 `creatorId`，最后按原顺序输出。缺行、同一行返回多次、达人 ID 不符或行号越界时，只把异常记录写入日志。其余行保留原判断，其中 `planned` 行暂归“需补信息”，待整批核对完毕后再确认。

### 3. 校验议价明细

`check_negotiation_items` 先比较数量，再按 `deliverableId` 核对唯一性与对应关系。同样两项也可能把 V1 重复填两次。T01 的两项均对应，等待人工确认。T02 缺少 V4，报告提示补齐。金额以币种最小单位表示，仅校验输入，不替用户决定报价。

工具返回 `aligned` 和平台交付物 ID 列表 `expected` 后，工作流再用提交明细复核。无论哪一方判为匹配，只要两次判断冲突，就记录 `items_conflict`，列出可识别的差异，将置信度降至 0.5，转人工核对。

### 4. 根据回执生成报告

`read_receipts` 按批次与行号识别重复回执。相同回执只计一次，冲突回执归到“需补信息”，不参与确定状态的统计。`render_report` 按第二题五类分组。对象 `I01/P01/3/C02` 表示请求 I01、项目 P01、第 3 行、达人 C02。`B07/2/C02` 则是历史批次 B07 的第 2 行。

报告节选如下。

```text
| B07 | 1 | 1 | 1 | 0 | 无送达凭证，实际送达数未知 |
```

从左到右是批次、入队、跳过、重复、本轮失败与送达情况。B07 的 3 行没有任何送达凭证。B08 的 `failed/drain_budget_exceeded` 表示本轮未投递，需由服务端队列在下一轮重试。Agent 只跟踪原记录。

若平台已明确返回 `failed`，但原因缺失或无法识别，仍计入本轮失败。报告保留批次、行号和达人 ID，日志只记录脱敏后的 `failed/unknown_reason`、来源和行引用。请人工核实原因，暂勿重发。

## 如何替换工具与隔离异常

工作流接收 `run_workflow(data, call_tool=...)`。默认调用 `LocalPlatform.call_tool(tool_name, params)`。测试可以传入 `unittest.mock.Mock`。接入真实 HTTPS 时，在同一位置传入由可信后端提供的客户端函数，保持工具名、参数和返回结构一致。认证、归属校验、邮箱解析与配额检查由服务端负责。仓库无需会话凭据或密钥。

`validate_call` 在调用前检查工具名和字段。E01 缺少项目 ID，E02 的 `params` 是一段故意截断的 JSON 字符串，二者均在调用前被拦截。E03 至 E05 模拟工具返回 429、401 和 403。每行错误只记录对象标识、来源、安全错误码和适用的等待秒数。日志采用每行一个 JSON 对象的格式。

```json
{"code": "HTTP_429", "ref": "E03", "retry_after_seconds": 30, "source": "gateway"}
```

429 提示调用方按 `Retry-After` 退避，本地演示不等待、不自动重放。401 提示重新认证，403 提示核对归属和权限。异常之后的 S02 仍能按关键词筛出 3 人。

## 四类异常的回归测试

从仓库根目录执行以下命令，可单独复跑新增的 11 项测试。它们在内存中构造输入或模拟工具返回值，不改动默认样例、报告和日志。

```powershell
python -X utf8 -B -m unittest agent_bridge.test_agent_bridge.WorkflowRegressionTests -v
```

| 场景 | 测试数 | 实测结果 |
| --- | ---: | --- |
| 失败回执 | 2 | B09 入队 1 行、失败 1 行。相同失败回执重复出现只计一次，未知原因原文未进入报告或日志 |
| 邀请工具漏行、乱序或返回冲突数据 | 4 | 缺第 2 行得到 `planned / missing_row / planned`。完整乱序结果可恢复，重复行号或 ID 不符记为 `conflicting_row`，无效行号记为 `invalid_row` |
| 筛选引用失效 | 2 | 重复 S01 被拦截，I01 未调用邀请工具。独立筛选返回 403 时，依赖请求也停止。换新编号重新筛选成功后可生成计划 |
| 议价结论与明细矛盾 | 3 | 即使 `aligned=true`，V1、V2 对照 V1、V9 仍报告缺少 V9、多出 V2。反向冲突、清单重复或返回类型错误也不会进入确认 |

**单独复现缺行问题。** 请求 `C05、C08、C01` 时让工具仅返回第 1、3 行。原来的整批长度检查导致正常行也丢失。改为逐行核对后，两侧计划保留，日志中只有 `I03/P01/2/C08` 一条异常，整批暂停确认。

```powershell
python -X utf8 -B -m unittest agent_bridge.test_agent_bridge.WorkflowRegressionTests.test_partial_plan_keeps_valid_rows_and_pauses_confirmation -v
```

## 实测与复核

以下为本地模拟数据运行记录。测试不依赖在线服务，未验证生产环境的实际授权或投递结果。

| 检查动作 | 本次结果 |
| --- | --- |
| 按文首命令执行测试 | 36 项全部通过，含 11 项新增回归测试及 200/201 个有效邮箱、1000/1001 行边界 |
| 逐行核对 S01 和 I01 | 筛出 6 人，其中 2 人待确认，3 行跳过，1 行重复 |
| 对照 B07、B08 原始回执检查报告 | B07 入队、跳过、重复各 1 行。B08 明确标注需重试 |
| 比对 E01–E05 与日志，检查后续 S02 | 5 条异常分别记录，后续请求成功 |
| 用 PowerShell `Test-Json` 对照第二题的 Schema | 默认样例的 9 组工具参数、20 条判断及新增回归测试产生的 84 条判断均通过校验 |
| 连跑两次并核对根目录和子目录的文件 | 两次生成的报告逐字节一致，日志也一致，两组副本分别相同 |

**本地查不到达人时的处理**　初次运行同批缺失达人测试时，输入 `C05、CX、C01` 只得到一条 `missing_field`。排查发现，批量查询字典时 CX 不存在，列表构造在进入计划函数前就中断。改为逐行查找，缺失项保留行号并单独记录。复测依次得到 `planned、missing_field、planned`。这里工具返回了 CX 的占位行。上面的 `missing_row` 则表示工具没有返回该行。

```powershell
python -X utf8 -B -m unittest agent_bridge.test_agent_bridge.WorkflowTests.test_missing_creator_isolated_in_same_batch -v
```

以下 PowerShell 命令可复核连续运行的一致性。每行结果均应为 `True`。

```powershell
python -X utf8 -B agent_bridge/agent_bridge.py
$first = @{}
foreach ($file in 'report.md', 'errors.log') {
    $first[$file] = (Get-FileHash -LiteralPath $file).Hash
}
python -X utf8 -B agent_bridge/agent_bridge.py
foreach ($file in 'report.md', 'errors.log') {
    $first[$file] -eq (Get-FileHash -LiteralPath $file).Hash
    $first[$file] -eq (Get-FileHash -LiteralPath (Join-Path 'agent_bridge' $file)).Hash
}
```

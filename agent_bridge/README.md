# agent_bridge　品牌达人合作工作流

本工具用于在本地跑通品牌达人合作平台的只读工作流：读取本地 JSON 样例后，依次完成达人筛选、逐行生成待审邀请计划、核对议价明细，并汇总平台已有的历史回执，最终输出结构化报告和脱敏错误日志。

## 运行与测试

工具仅依赖 Python 3.10 及以上版本的标准库（本机实测环境为 Windows + Python 3.13.9）。在仓库根目录执行以下命令：

```powershell
python -X utf8 -B agent_bridge/agent_bridge.py
python -X utf8 -B -m unittest discover -s agent_bridge -v
```

第一条命令读取 [fixtures/fixtures.json](fixtures/fixtures.json)，生成 [report.md](report.md) 与 [errors.log](errors.log)，并在仓库根目录同步写入一份内容一致的副本；第二条命令运行全部 [单元与集成测试](test_agent_bridge.py)。`-X utf8` 用于固定 UTF-8 编码，`-B` 用于避免生成字节码缓存。

默认样例运行后的控制台输出如下：

```text
decisions=20 errors=5 outputs=report.md,errors.log
```

这 20 条判断包含 5 条预设异常（缺字段、损坏 JSON、429 限流、401 认证失败、403 权限不足）。单条请求异常会被隔离记录，其余请求继续执行，退出码保持为 `0`；如果整份输入文件不可读或顶层 JSON 无法解析，程序会生成诊断记录并以退出码 `1` 结束。

如需切换测试数据或单独指定输出位置，可通过命令行参数覆盖（指定 `--output-dir` 后只写入该目录）：

```powershell
python -X utf8 -B agent_bridge/agent_bridge.py --fixtures agent_bridge/fixtures/fixtures.json --output-dir ./trial
```

## 代码主流程说明

打开 [agent_bridge.py](agent_bridge.py)，可以顺着默认样例中的 `S01` 与 `I01` 快速理清数据流：`creators`、`projects`、`threads` 模拟平台侧的可信档案，`requests` 是待执行的工具请求，`receipts` 是历史批次的逐行回执，`mockHttp` 用于触发指定的 HTTP 异常。

### 1. 达人筛选

`filter_creators` 默认匹配 TikTok 平台、`Global` 地区、`all` 语言和 `pro` 模式，粉丝量与平均播放量的上下限均包含端点；启用 `keyword` 模式后，按 `aiQuery` 对达人名称做不区分大小写的子串匹配。联系方式检查要求 `hasContact is True`，避免数字 `1` 或字符串 `"true"` 混入。

样例中的 `S01` 筛选美国地区、粉丝量达到 10 万的达人，按平均播放量降序排列并在同分时保持输入顺序，依次筛出 `C05、C01、C02、C03、C06、C07`；C04 虽然播放量最高，但缺少联系方式标记，被自动过滤。

### 2. 生成邀请计划

`run_workflow` 读取 `I01` 中的 `fromScreen` 引用，取出 `S01` 的达人 ID 列表，组装成第 2 题约定的 `projectId` 与 `creatorIds` 参数后交给 `LocalPlatform`。平台内部再根据 ID 查出达人档案，调用 `plan_invite_batch`。样例用不含真实地址的 `emailKey` 表示有效邮箱分组（同组即同邮箱，`null` 表示缺少有效邮箱），该字段只在模拟平台内部用于去重。

同一次运行要求 `requestId` 唯一。若遇到重复编号，入口会直接拦截并使旧的同名筛选结果失效，依赖该编号的邀请请求也会同步停止，换用新编号重新筛选后即可继续。

| 原行 | 达人 | 计划状态 | 判定依据 |
| ---: | --- | --- | --- |
| 1、2 | C05、C01 | `planned` | 具备有效邮箱且无历史记录，列入待审计划 |
| 3 | C02 | `skipped/no_email` | 存在联系方式标记，但缺少有效邮箱 |
| 4 | C03 | `duplicate/duplicate_email` | 与 C01 共用邮箱 |
| 5、6 | C06、C07 | `skipped/already_queued`、`skipped/already_sent` | 项目 P01 中已有邀请记录 |

容量校验分两层执行：原始输入超过 1000 行时在入口直接拒绝；随后用两个集合分别跟踪达人 ID 与有效邮箱分组，区分 `duplicate_in_request` 和 `duplicate_email`。若去重后的有效邮箱超过 200 个，整批原本可计划的行统一转为 `blocked/batch_limit_exceeded`，其余行保留各自的跳过或重复原因，方便运营缩减名单或拆批。

拿到工具返回后，`plan_decisions` 按原始行号归组并逐行核对 `creatorId`，恢复原始顺序。一旦发现缺行、行号重复、达人 ID 不符或行号越界，异常行记入错误日志，其余正常行保留原证据并暂转“需补信息”，待整批核对补齐后再进入确认环节。

### 3. 议价明细核对

`check_negotiation_items` 同时核对数量、唯一性与 `deliverableId` 集合对应关系，避免“总项数相同但重复填报同一交付物”的情况。样例中 T01 两项一一对应，进入待确认；T02 缺少 V4，报告直接提示补齐。报价金额以币种最小单位表示，方便后续对接多币种场景。

当工具返回 `aligned` 与平台交付物列表 `expected` 后，工作流会再根据提交明细做一次交叉复核。如果工具标记与实际明细存在矛盾，即记为 `items_conflict`，列出具体缺项或多余项并将置信度设为 `0.5`，交由人工核查。

### 4. 回执汇总与报告渲染

`read_receipts` 按批次号与行号对历史回执去重：完全一致的重复回执只计一次，内容冲突的回执单独归入“需补信息”等待核实。`render_report` 按第 2 题五类分组渲染，对象标识如 `I01/P01/3/C02` 对应请求 I01、项目 P01、第 3 行、达人 C02，而 `B07/2/C02` 对应历史批次 B07 的第 2 行。

报告中的批次汇总节选如下：

```text
| B07 | 1 | 1 | 1 | 0 | 无送达凭证，实际送达数未知 |
```

各列依次为批次、入队、跳过、重复、本轮失败与送达情况。B07 尚无送达凭证；B08 中的 `failed/drain_budget_exceeded` 属于本轮排空预算耗尽，由服务端队列在下一轮自动重试，Agent 只需继续跟踪原记录。如果平台返回 `failed` 但缺少可识别的原因码，报告仍将其计入本轮失败并保留达人身份，日志则只记录脱敏后的 `failed/unknown_reason`、来源与行引用，交人工核实。

## 工具替换位与异常隔离

`run_workflow(data, call_tool=...)` 默认使用 `LocalPlatform.call_tool(tool_name, params)`，单元测试可直接传入 `unittest.mock.Mock`。后续接入真实 HTTPS 网关时，只需在相同位置注入可信后端提供的客户端函数并保持输入输出契约一致，认证、归属校验、邮箱解析与配额预检均由服务端完成。

`validate_call` 会在真正调用工具前完成白名单校验。样例中 `E01`（缺少项目 ID）与 `E02`（截断的 JSON 字符串）在入口即被拦截；`E03`～`E05` 模拟网关返回 429、401 和 403。每条日志采用单行 JSON 格式，仅保留对象标识、来源、安全错误码与适用的等待秒数：

```json
{"code": "HTTP_429", "ref": "E03", "retry_after_seconds": 30, "source": "gateway"}
```

遇到 429 时，工作流按 `Retry-After` 给出退避建议（本地离线运行直接记录结果，不阻塞等待）；401 提示重新认证，403 提示核对归属与角色。上述异常全部隔离后，后续请求 `S02` 依然正常筛出 3 位达人。

## 四类异常的回归测试

在仓库根目录运行以下命令，可单独复跑 11 项回归测试。这组测试在内存中构造边界响应，与默认样例相互独立：

```powershell
python -X utf8 -B -m unittest agent_bridge.test_agent_bridge.WorkflowRegressionTests -v
```

| 测试场景 | 用例数 | 验证结果 |
| --- | ---: | --- |
| 未知原因的失败回执 | 2 | B09 统计为入队 1 行、失败 1 行；重复失败回执只计一次，上游未知错误原文不进入报告或日志 |
| 邀请工具漏行、乱序或冲突 | 4 | 缺第 2 行时得到 `planned / missing_row / planned`；完整乱序结果自动还原；重复行号或 ID 错配记为 `conflicting_row`，越界行号记为 `invalid_row` |
| 筛选引用失效 | 2 | 重复编号 `S01` 被拦截，依赖它的 `I01` 停止调用邀请工具；前置筛选返回 403 时依赖请求同样中止；换用新编号重筛成功后可正常生成计划 |
| 议价结论与明细矛盾 | 3 | 即使工具返回 `aligned=true`，V1/V2 对照平台 V1/V9 仍准确报出缺少 V9、多出 V2；反向冲突、清单重复或返回类型异常均转人工核查 |

**单独复现漏行问题**：请求 `C05、C08、C01` 时模拟工具仅返回第 1、3 行。早期整批长度校验会导致正常行一并丢失；改为按行号逐行对账后，两侧计划均得以保留，日志中仅记录 `I03/P01/2/C08` 一条异常，并暂停整批确认。

```powershell
python -X utf8 -B -m unittest agent_bridge.test_agent_bridge.WorkflowRegressionTests.test_partial_plan_keeps_valid_rows_and_pauses_confirmation -v
```

## 实测与复核

以下核对记录均基于本地模拟数据实测生成，用于验证筛选、去重、议价核对及异常隔离逻辑：

| 检查项 | 实测结论 |
| --- | --- |
| 运行全部单测 | 36 项通过，覆盖 11 项异常回归及 200/201 邮箱、1000/1001 行边界 |
| 核对 S01 筛选与 I01 邀请计划 | 筛出 6 人，其中 2 人待确认、3 行跳过、1 行重复 |
| 对照 B07、B08 原始回执检查报告 | B07 入队、跳过、重复各 1 行；B08 明确标注由服务端重试 |
| 检查 E01–E05 日志与后续请求 | 5 条异常全部脱敏记录，后续 S02 正常筛出 3 人 |
| 使用 PowerShell `Test-Json` 校验 Schema | 默认样例的 9 组工具参数、20 条判断以及回归测试产出的 84 条判断均通过校验 |
| 连续运行两次并比对副本哈希 | 两次生成的报告与日志各自逐字节一致，根目录与子目录副本完全相同 |

**同批缺失达人的隔离修复**：初次运行同批缺失达人用例（输入 `C05、CX、C01`）时，整批只得到一条 `missing_field`。定位发现批量字典查找在遇到不存在的 `CX` 时提前抛错，打断了列表构造。改为逐行查找并为缺失 ID 保留原行占位后，复测依次产出 `planned、missing_field、planned`，与上文工具漏返回整行（`missing_row`）的场景形成互补验证：

```powershell
python -X utf8 -B -m unittest agent_bridge.test_agent_bridge.WorkflowTests.test_missing_creator_isolated_in_same_batch -v
```

可用以下 PowerShell 脚本复核连续运行的一致性（四次比对输出均应为 `True`）：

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

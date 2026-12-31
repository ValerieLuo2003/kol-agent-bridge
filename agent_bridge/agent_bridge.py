"""本地只读工作流。工具只筛选、做计划和校验草稿，不执行任何平台写操作。"""

import argparse
import json
import math
import re
from collections import Counter
from pathlib import Path
from urllib.error import HTTPError


HERE = Path(__file__).resolve().parent
DEFAULT_INPUT = HERE / "fixtures" / "fixtures.json"
CATEGORIES = ("可推进", "需补信息", "需人确认", "越权拒绝", "成本受限")
MAX_ROWS, MAX_EMAILS = 1000, 200


class Forbidden(ValueError):
    """禁止的工具或参数。异常消息不携带用户输入。"""


def require(condition):
    if not condition:
        raise ValueError("invalid_data")


def identifier(value):
    require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]+", value))
    return value


def fields(obj, required, optional=()):
    """只接收约定字段。缺字段与越权传参分开处理。"""
    require(isinstance(obj, dict))
    if set(obj).difference(required, optional):
        raise Forbidden("unexpected_field")
    if not set(required).issubset(obj):
        raise KeyError("missing_field")


# 1. 业务函数。只使用传入的数据，不读文件、不修改输入。
def validate_criteria(criteria):
    text_keys = {"platform", "region", "language", "skinTone", "gender", "mode", "aiQuery"}
    limits = {"followerMin", "followerMax", "avgViewsMin", "avgViewsMax"}
    fields(criteria, (), text_keys | limits)
    for key in text_keys.intersection(criteria):
        require(isinstance(criteria[key], str) and criteria[key].strip())
    mode = criteria.get("mode", "pro")
    require(mode in ("pro", "keyword") and (mode == "keyword") == ("aiQuery" in criteria))
    for key in limits.intersection(criteria):
        n = criteria[key]
        require(type(n) is int or (key.startswith("avg") and type(n) is float and math.isfinite(n)))
        require(n >= 0)
    for key in ("follower", "avgViews"):
        require(criteria.get(key + "Min", 0) <= criteria.get(key + "Max", math.inf))


def filter_creators(creators, criteria):
    """按平均播放量降序。Python 稳定排序会保留同分达人的原始顺序。"""
    validate_criteria(criteria)
    wanted = {"platform": "TikTok", "region": "Global", "language": "all", **criteria}
    if wanted["region"] == "Global":
        del wanted["region"]
    if wanted["language"] == "all":
        del wanted["language"]
    query = criteria.get("aiQuery", "").strip().casefold()
    matches = []
    for creator in creators:
        if creator.get("hasContact") is not True:
            continue
        if any(k in wanted and creator.get(k) != wanted[k]
               for k in ("platform", "region", "language", "gender", "skinTone")):
            continue
        if query and query not in creator["name"].casefold():
            continue
        if not criteria.get("followerMin", 0) <= creator["followers"] <= criteria.get("followerMax", math.inf):
            continue
        if not criteria.get("avgViewsMin", 0) <= creator["avgViews"] <= criteria.get("avgViewsMax", math.inf):
            continue
        matches.append(creator)
    return sorted(matches, key=lambda c: c["avgViews"], reverse=True)


def plan_invite_batch(creators, project):
    """输入为平台解析出的记录，emailKey 只用于判重，绝不返回。"""
    require(1 <= len(creators) <= MAX_ROWS)
    forbidden = {"email", "recipient", "recipients", "recipientEmail", "customEmail", "send"}
    if forbidden.intersection(project) or any(forbidden.intersection(c) for c in creators):
        raise Forbidden("custom_recipient")
    require(type(project["expired"]) is bool and isinstance(project["history"], dict))
    seen_ids, seen_keys = set(), set()
    rows = []
    for index, creator in enumerate(creators, start=1):
        cid = identifier(creator["creatorId"])
        key = creator.get("emailKey")
        previous = project["history"].get(cid)
        if creator.get("missing"):
            status, reason = "failed", "missing_field"
        elif cid in seen_ids:
            status, reason = "duplicate", "duplicate_in_request"
        elif project["expired"]:
            status, reason = "skipped", "project_expired"
        elif previous in ("queued", "sent"):
            status, reason = "skipped", "already_" + previous
        elif creator.get("hasContact") is not True or not key:
            status, reason = "skipped", "no_email"
        elif key in seen_keys:
            status, reason = "duplicate", "duplicate_email"
        else:
            seen_keys.add(key)
            status, reason = "planned", None
        seen_ids.add(cid)
        rows.append({"row": index, "creatorId": cid, "status": status, "reason": reason})

    # 必须先看完整批次，超限时不能让前 200 行看起来仍可直接执行。
    if len(seen_keys) > MAX_EMAILS:
        for row in rows:
            if row["status"] == "planned":
                row.update(status="blocked", reason="batch_limit_exceeded")
    return rows


def check_negotiation_items(items, deliverables):
    """同时检查数量、唯一性和对应关系，允许交付物顺序不同。"""
    if not items or len(items) != len(deliverables):
        return False
    proposed = [identifier(i["deliverableId"]) for i in items]
    expected = [identifier(d["deliverableId"]) for d in deliverables]
    return same_deliverables(proposed, expected)


def same_deliverables(proposed, expected):
    """两份非空清单都须无重复，且包含相同的交付物。"""
    unique = set(proposed)
    return 0 < len(unique) == len(proposed) == len(expected) and unique == set(expected)


# 2. 工具契约。先过白名单，再进入可替换的调用层。
def validate_call(tool_name, params):
    if tool_name == "screen_creators":
        validate_criteria(params)
    elif tool_name == "plan_invite_batch":
        fields(params, ("projectId", "creatorIds"))
        identifier(params["projectId"])
        ids = params["creatorIds"]
        require(isinstance(ids, list) and 1 <= len(ids) <= MAX_ROWS)
        for cid in ids:
            identifier(cid)
    elif tool_name == "draft_negotiation":
        fields(params, ("threadId", "negotiationItems"))
        identifier(params["threadId"])
        items = params["negotiationItems"]
        require(isinstance(items, list) and items)
        for item in items:
            fields(item, ("deliverableId", "amountMinor"))
            identifier(item["deliverableId"])
            require(type(item["amountMinor"]) is int and item["amountMinor"] >= 0)
    else:
        raise Forbidden("unknown_tool")


def validate_creator(record):
    """先隔离不完整的达人记录，避免一个坏值使整轮排序失败。"""
    for field in ("name", "platform", "region", "language"):
        require(isinstance(record[field], str) and record[field].strip())
    require(type(record["hasContact"]) is bool)
    require(type(record["followers"]) is int and record["followers"] >= 0)
    views = record["avgViews"]
    require(type(views) in (int, float) and math.isfinite(views) and views >= 0)
    if record.get("emailKey") is not None:
        identifier(record["emailKey"])


class LocalPlatform:
    """只在此处模拟平台数据。工具请求没有设置历史状态或邮箱分组的入口。"""

    def __init__(self, data, on_error):
        self.http = []
        for pos, fault in enumerate(data.get("mockHttp", []), 1):
            try:
                validate_call(fault["tool"], fault["params"])
                require(fault["status"] in (401, 403, 429))
                self.http.append(fault)
            except (KeyError, TypeError, ValueError) as exc:
                on_error(f"mockHttp/{pos}", exc)
        self.creators = self._index(data.get("creators", []), "creatorId", on_error)
        self.projects = self._index(data.get("projects", []), "projectId", on_error)
        self.threads = self._index(data.get("threads", []), "threadId", on_error)

    @staticmethod
    def _index(rows, key, on_error):
        index = {}
        for pos, row in enumerate(rows, 1):
            try:
                oid = identifier(row[key])
                require(oid not in index)
                if key == "creatorId":
                    validate_creator(row)
                index[oid] = row
            except (TypeError, KeyError, ValueError, OverflowError) as exc:
                on_error(f"{key}/{pos}", exc)
        return index

    def call_tool(self, tool_name, params):
        validate_call(tool_name, params)
        # 使用与真实 HTTP 客户端相同的错误路径，不在业务代码里判断演示用的地区。
        for fault in self.http:
            if fault["tool"] == tool_name and fault["params"] == params:
                headers = {"Retry-After": str(fault.get("retryAfter", ""))}
                raise HTTPError("", fault["status"], "mock", headers, None)

        if tool_name == "screen_creators":
            selected = filter_creators(self.creators.values(), params)
            return [c["creatorId"] for c in selected]
        if tool_name == "plan_invite_batch":
            project = self.projects[params["projectId"]]
            # 对失效 ID 保留占位和原行号，避免一次 KeyError 丢掉整个批次。
            records = [self.creators.get(cid, {"creatorId": cid, "missing": True})
                       for cid in params["creatorIds"]]
            return plan_invite_batch(records, project)
        if tool_name == "draft_negotiation":
            expected = self.threads[params["threadId"]]["deliverables"]
            items = params["negotiationItems"]
            return {
                "aligned": check_negotiation_items(items, expected),
                "expected": [identifier(d["deliverableId"]) for d in expected],
            }
        raise Forbidden("unknown_tool")


# 3. 第二题的结构化输出。证据只取允许的标识与状态码。
def decision(ref, category, code, summary, action, *, source="tool", retry=None, uncertain=False):
    evidence = {"source": source, "ref": ref, "code": code}
    if retry is not None:
        evidence["retry_after_seconds"] = retry
    return {
        "object_id": ref, "category": category, "confidence": 0.5 if uncertain else 1,
        "summary": summary, "blockers": [] if category == "可推进" else [summary],
        "recommended_next_action": action, "evidence": [evidence],
    }


# 表中没有的状态不能直接拼进报告，尤其不能靠猜测补成投递成功。
ROW_RULES = {
    "planned": ("需人确认", "可列入邀请计划，尚未入队", "在平台核对名单、项目和文案。"),
    "skipped/no_email": ("需补信息", "无有效邮箱，已跳过", "在平台核对联系方式。"),
    "skipped/project_expired": ("需补信息", "项目已过期，已跳过", "改选有效项目。"),
    "skipped/already_queued": ("可推进", "此前已排队，本次跳过", "跟踪原队列记录。"),
    "skipped/already_sent": ("可推进", "已有历史发送记录，本次跳过", "核对原记录，不重复邀请。"),
    "duplicate/duplicate_in_request": ("可推进", "请求内达人重复", "保留首次记录。"),
    "duplicate/duplicate_email": ("可推进", "邮箱重复，本行未另发", "仅跟踪原记录。"),
    "blocked/batch_limit_exceeded": ("需补信息", "不同有效邮箱超过 200 个，整批暂停", "缩小名单或拆批复核。"),
    "queued": ("可推进", "仅确认已入队，送达未知", "稍后查询投递回执。"),
    "failed/drain_budget_exceeded": ("可推进", "本轮未投递，需重试", "由服务端队列下轮重试，勿重新邀请。"),
    "failed/unknown_reason": ("需补信息", "本轮失败，原因待核实", "请人工核对原回执，暂勿重发。"),
}


def invite_decision(prefix, row, source):
    number = row["row"]
    require(type(number) is int and number > 0)
    cid = identifier(row["creatorId"])
    status = row["status"]
    allowed = ("planned", "skipped", "duplicate", "blocked") if source == "tool" else (
        "queued", "skipped", "duplicate", "failed")
    require(status in allowed)
    if status in ("planned", "queued"):
        require(not row.get("reason"))
        code = status
    elif status == "failed":
        # 已知失败仍要计数。只采信约定的原因，不能回显上游错误正文。
        code = ("failed/drain_budget_exceeded" if row.get("reason") == "drain_budget_exceeded"
                else "failed/unknown_reason")
    else:
        code = status + "/" + identifier(row["reason"])
    require(code in ROW_RULES)
    category, summary, action = ROW_RULES[code]
    ref = f"{prefix}/{number}"
    result = decision(ref, category, code, summary, action, source=source,
                      uncertain=code == "failed/unknown_reason")
    result["object_id"] = f"{ref}/{cid}"
    return result


def negotiation_decision(ref, params, result):
    require(isinstance(result, dict) and isinstance(result["expected"], list))
    require(type(result["aligned"]) is bool)
    offered = [i["deliverableId"] for i in params["negotiationItems"]]
    expected = [identifier(d) for d in result["expected"]]
    verified = same_deliverables(offered, expected)
    if verified and result["aligned"]:
        return decision(ref, "需人确认", "items_aligned", f"{len(offered)} 项交付物逐一对应，草稿未提交",
                        "由品牌方核对金额并决定是否提交。")
    missing = sorted(set(expected) - set(offered))
    extra = sorted(set(offered) - set(expected))
    duplicates = sorted(k for k, n in Counter(offered).items() if n > 1)
    repeated_targets = sorted(k for k, n in Counter(expected).items() if n > 1)
    details = [label + " " + "、".join(ids) for label, ids in
               (("缺少", missing), ("多出", extra), ("报价重复", duplicates),
                ("平台清单重复", repeated_targets)) if ids]
    if verified != result["aligned"]:
        summary = "；".join(["工具结论与交付物明细冲突", *details])
        return decision(ref, "需补信息", "items_conflict", summary,
                        "暂停确认，请人工核对报价线程与工具返回的清单。", uncertain=True)
    return decision(ref, "需补信息", "items_misaligned", "；".join(details) or "交付物清单异常",
                    "对照报价线程核对每一项后重新校验。")


def error_decision(ref, exc):
    """只根据异常类型和安全的 HTTP 字段生成提示，不打印异常原文。"""
    if isinstance(exc, HTTPError):
        if exc.code == 429:
            raw = str((exc.headers or {}).get("Retry-After", "")).strip()
            seconds = int(raw) if re.fullmatch(r"[0-9]{1,9}", raw) else None
            wait = f"等待 {seconds} 秒" if seconds is not None else "核对配额窗口"
            return decision(ref, "成本受限", "HTTP_429", "触发配额限制",
                            wait + "后再重试，不立即重放。", source="gateway", retry=seconds)
        if exc.code in (401, 403):
            action = "请在平台重新认证。" if exc.code == 401 else "核实项目归属和角色权限。"
            summary = "认证未通过" if exc.code == 401 else "没有操作权限"
            return decision(ref, "越权拒绝", f"HTTP_{exc.code}", summary, action, source="gateway")
    if isinstance(exc, Forbidden):
        return decision(ref, "越权拒绝", "forbidden", "工具或参数未获授权",
                        "仅使用约定字段，写操作转平台确认。", source="rule")
    if isinstance(exc, (json.JSONDecodeError, UnicodeDecodeError)):
        code, summary, action = "json_parse_error", "无法解析 JSON", "检查该条数据的编码和 JSON 语法。"
    elif isinstance(exc, KeyError):
        code, summary, action = "missing_field", "缺少字段或引用记录", "核对必填字段及关联对象。"
    elif isinstance(exc, OSError):
        code, summary, action = "io_error", "数据读取失败", "核对输入来源或服务可用性。"
    else:
        code, summary, action = "invalid_data", "字段或状态不符合约定", "核对类型、范围和原始回执。"
    return decision(ref, "需补信息", code, summary, action, source="gateway", uncertain=True)


ROW_ERRORS = (ValueError, KeyError, TypeError, OverflowError, OSError)


def plan_decisions(prefix, creator_ids, response):
    """用请求中的行号和达人 ID 对账。缺行、重行和错行都不能覆盖其他行。"""
    require(isinstance(response, list))
    groups = [[] for _ in creator_ids]
    extra = []
    for pos, row in enumerate(response, 1):
        number = row.get("row") if isinstance(row, dict) else None
        if type(number) is int and 1 <= number <= len(groups):
            groups[number - 1].append(row)
        else:
            # 无法归属的行只记录响应位置，避免把未知的达人 ID 当作请求中的对象。
            extra.append(decision(f"{prefix}/response/{pos}", "需补信息", "invalid_row",
                                  "返回行号无效", "请平台核对原始行号，暂停整批确认。",
                                  source="gateway", uncertain=True))

    results = []
    for number, (cid, group) in enumerate(zip(creator_ids, groups), 1):
        ref = f"{prefix}/{number}/{cid}"
        if not group:
            result = decision(ref, "需补信息", "missing_row", "工具未返回该行",
                              "按原行号和达人 ID 补查，暂停整批确认。", source="gateway", uncertain=True)
        elif len(group) != 1 or group[0].get("creatorId") != cid:
            result = decision(ref, "需补信息", "conflicting_row", "行号重复或达人 ID 不符",
                              "请平台核对该行，暂停整批确认。", source="gateway", uncertain=True)
        else:
            row = group[0]
            try:
                if row["status"] == "failed" and row.get("reason") == "missing_field":
                    raise KeyError("creatorId")
                result = invite_decision(prefix, row, "tool")
            except ROW_ERRORS as exc:
                result = error_decision(ref, exc)
        results.append(result)

    results.extend(extra)
    errors = [r["evidence"][0] for r in results if r["evidence"][0]["source"] == "gateway"]
    if errors:
        # 正常行仍保留 planned 证据，整批补齐之前不交给用户确认。
        for result in results:
            if result["evidence"][0]["code"] == "planned":
                result.update(category="需补信息", blockers=["本批返回结果不完整或有冲突"],
                              recommended_next_action="暂停整批确认，待异常行核对完毕后复核名单。")
    return results, errors


def read_receipts(rows, record_error):
    """同一批次同一行只计一次。快照相互冲突时，不能自行选一个状态。"""
    by_ref = {}
    for index, row in enumerate(rows, 1):
        try:
            if isinstance(row, str):
                row = json.loads(row)
            result = invite_decision(identifier(row["batchId"]), row, "platform")
            ref = result["evidence"][0]["ref"]
            if ref in by_ref and by_ref[ref] != result:
                by_ref[ref] = decision(ref, "需补信息", "conflicting_receipt", "同一行有冲突回执",
                                       "请平台负责人核对原始状态。", source="rule", uncertain=True)
            else:
                by_ref[ref] = result
        except ROW_ERRORS as exc:
            record_error(f"receipt/{index}", exc)
    return by_ref.values()


def run_workflow(data, call_tool=None):
    """传入同签名的 call_tool(tool_name, params) 即可替换为受控 HTTPS 客户端。"""
    results, errors = [], []
    screens = {}
    seen_requests = set()

    def record_issue(result):
        results.append(result)
        errors.append(result["evidence"][0])

    def record_error(ref, exc):
        record_issue(error_decision(ref, exc))

    if call_tool is None:
        call_tool = LocalPlatform(data, record_error).call_tool

    for index, request in enumerate(data.get("requests", []), 1):
        ref = f"request/{index}"
        try:
            ref = identifier(request["requestId"])
            # 先处理 ID 冲突，即使重复请求的参数损坏，也不能再引用旧名单。
            if ref in seen_requests:
                screens.pop(ref, None)
                record_issue(decision(f"request/{index}/{ref}", "需补信息", "duplicate_request_id",
                                      "请求 ID 重复，原引用已失效", "请使用新 ID 重新发起请求。",
                                      source="rule", uncertain=True))
                continue
            seen_requests.add(ref)
            tool_name = request["tool"]
            raw = request["params"]
            params = json.loads(raw) if isinstance(raw, str) else raw
            if "fromScreen" in request:
                # 上一步只交出 ID。来源指定在工作流里，不向平台传递额外字段。
                require(tool_name == "plan_invite_batch")
                fields(params, ("projectId",))
                identifier(params["projectId"])
                screen_id = identifier(request["fromScreen"])
                if screen_id not in screens:
                    record_issue(decision(ref, "需补信息", "screen_unavailable",
                                          f"筛选结果 {screen_id} 不可用，未生成计划",
                                          "核对筛选是否成功，并引用唯一的筛选请求 ID。",
                                          source="rule", uncertain=True))
                    continue
                ids = screens[screen_id]
                if not ids:
                    results.append(decision(ref, "需补信息", "empty_selection", "没有可邀请的候选人",
                                            "调整筛选条件后再生成计划。"))
                    continue
                params = {**params, "creatorIds": ids}
            validate_call(tool_name, params)
            response = call_tool(tool_name, params)
            if tool_name == "screen_creators":
                require(isinstance(response, list))
                matches = [identifier(cid) for cid in response]
                screens[ref] = matches
                preview = "、".join(matches[:10]) + ("…" if len(matches) > 10 else "")
                results.append(decision(ref, "可推进", "screened",
                                        f"匹配 {len(matches)} 人" + (f"（{preview}）" if matches else ""),
                                        "核对候选人后准备邀请计划。" if matches else "调整筛选条件。"))
            elif tool_name == "plan_invite_batch":
                prefix = ref + "/" + params["projectId"]
                rows, issues = plan_decisions(prefix, params["creatorIds"], response)
                results.extend(rows)
                errors.extend(issues)
            else:
                draft = negotiation_decision(ref + "/" + params["threadId"], params, response)
                if draft["evidence"][0]["code"] == "items_conflict":
                    record_issue(draft)
                else:
                    results.append(draft)
        except ROW_ERRORS as exc:
            record_error(ref, exc)

    # 已存在的回执来自平台，和本轮的邀请计划分开处理。
    for receipt in read_receipts(data.get("receipts", []), record_error):
        if receipt["evidence"][0]["code"] == "failed/unknown_reason":
            record_issue(receipt)
        else:
            results.append(receipt)
    return results, errors


# 4. 渲染与命令行。分类顺序、原始行序、编码和换行固定，报告不包含当前时间。
def render_report(results):
    counts = Counter(r["category"] for r in results)
    lines = ["# 达人合作工作流报告", "",
             " · ".join(f"{c} {counts[c]}" for c in CATEGORIES), "",
             "本次仅做筛选、邀请计划和议价校验。投递状态来自独立的历史回执。", ""]
    batches = {}
    for result in results:
        ev = result["evidence"][0]
        if ev["source"] == "platform":
            batch = ev["ref"].split("/")[0]
            batches.setdefault(batch, Counter())[ev["code"].split("/")[0]] += 1
    if batches:
        lines.extend(["## 平台回执汇总", "",
                      "| 批次 | 入队 | 跳过 | 重复 | 本轮失败 | 送达情况 |",
                      "| --- | ---: | ---: | ---: | ---: | --- |"])
        for batch, n in batches.items():
            lines.append(f"| {batch} | {n['queued']} | {n['skipped']} | {n['duplicate']} "
                         f"| {n['failed']} | 无送达凭证，实际送达数未知 |")
        lines.append("")
    for category in CATEGORIES:
        lines.extend([f"## {category}（{counts[category]}）", ""])
        if not counts[category]:
            lines.extend(["无记录。", ""])
            continue
        lines.extend(["| 对象标识 | 分类 | 证据 | 结论 | 建议下一步 |", "| --- | --- | --- | --- | --- |"])
        for row in results:
            if row["category"] != category:
                continue
            ev = row["evidence"][0]
            evidence = f"{ev['source']} / `{ev['code']}`"
            if "retry_after_seconds" in ev:
                evidence += f"（Retry-After {ev['retry_after_seconds']}s）"
            lines.append(f"| `{row['object_id']}` | {category} | {evidence} | {row['summary']} "
                         f"| {row['recommended_next_action']} |")
        lines.append("")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", type=Path, default=DEFAULT_INPUT, help="本地 JSON 样例路径")
    parser.add_argument("--output-dir", type=Path, help="只写入指定目录，适合试验")
    args = parser.parse_args(argv)
    exit_code = 0
    try:
        data = json.loads(args.fixtures.read_text(encoding="utf-8-sig"))
        require(isinstance(data, dict))
        for key in ("requests", "receipts", "creators", "projects", "threads", "mockHttp"):
            require(isinstance(data.get(key, []), list))
        results, errors = run_workflow(data)
    except ROW_ERRORS as exc:
        # 整份文件不可读时无法确定各行边界，生成诊断并以非零退出码结束。
        failure = error_decision("fixtures", exc)
        results, errors = [failure], failure["evidence"]
        exit_code = 1

    report = render_report(results)
    log = "".join(json.dumps(e, ensure_ascii=False, sort_keys=True) + "\n" for e in errors)
    targets = [args.output_dir] if args.output_dir else [HERE, HERE.parent]
    for folder in targets:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "report.md").write_text(report, encoding="utf-8", newline="\n")
        (folder / "errors.log").write_text(log, encoding="utf-8", newline="\n")
    print(f"decisions={len(results)} errors={len(errors)} outputs=report.md,errors.log")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())

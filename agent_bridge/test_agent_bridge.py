"""用本地数据验证筛选、邀请和议价的业务边界。"""

import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock
from urllib.error import HTTPError

if __package__:
    from . import agent_bridge as bridge
else:
    import agent_bridge as bridge


def creator(number, **changes):
    """为每条测试数据分配独立的达人 ID 和邮箱分组。"""
    return {
        "creatorId": f"C{number}", "name": f"Studio {number}",
        "platform": "TikTok", "region": "US", "language": "en",
        "gender": "female", "skinTone": "S2", "followers": 1000,
        "avgViews": 500, "hasContact": True, "emailKey": f"K{number}",
        **changes,
    }


class ScreeningTests(unittest.TestCase):
    def test_defaults_and_stable_order(self):
        """默认只看 TikTok，全球不限语言，播放量相同时保持输入顺序。"""
        rows = [creator(2, region="JP", language="ja"), creator(1),
                creator(3, avgViews=600), creator(4, platform="YouTube")]
        result = bridge.filter_creators(rows, {})
        self.assertEqual([r["creatorId"] for r in result], ["C3", "C2", "C1"])

    def test_keyword_requires_real_boolean_contact(self):
        """即使用关键词匹配，也要排除整数 1 和字符串形式的真值。"""
        rows = [creator(1), creator(2, name="Market")]
        rows += [creator(i, hasContact=value) for i, value in enumerate([False, 1, "true"], 3)]
        result = bridge.filter_creators(rows, {"mode": "keyword", "aiQuery": "Studio"})
        self.assertEqual([r["creatorId"] for r in result], ["C1"])

    def test_combined_filters_and_inclusive_bounds(self):
        criteria = {"region": "US", "language": "en", "skinTone": "S2", "gender": "female",
                    "followerMin": 1000, "followerMax": 2000, "avgViewsMin": 500, "avgViewsMax": 800}
        rows = [creator(1), creator(2, followers=2000, avgViews=800),
                creator(3, region="JP"), creator(4, language="ja"),
                creator(5, gender="male"), creator(6, skinTone="S1"),
                creator(7, followers=999), creator(8, followers=2001),
                creator(9, avgViews=499), creator(10, avgViews=801)]
        result = bridge.filter_creators(rows, criteria)
        self.assertEqual([r["creatorId"] for r in result], ["C2", "C1"])

    def test_invalid_criteria(self):
        for criteria in [{"mode": "keyword"}, {"mode": "keyword", "aiQuery": " "},
                         {"followerMin": 5, "followerMax": 4}, {"hasContact": False}]:
            with self.subTest(criteria=criteria), self.assertRaises(ValueError):
                bridge.filter_creators([creator(1)], criteria)


class InvitePlanTests(unittest.TestCase):
    def setUp(self):
        self.project = {"projectId": "P01", "expired": False, "history": {}}

    def test_row_order_and_duplicate_reasons(self):
        """达人重复、邮箱重复和无邮箱应分别说明，保留原行号。"""
        rows = [creator(1), creator(1), creator(2, emailKey="K1"), creator(3, emailKey=None)]
        result = bridge.plan_invite_batch(rows, self.project)
        self.assertEqual([r["row"] for r in result], [1, 2, 3, 4])
        self.assertEqual([r["status"] for r in result], ["planned", "duplicate", "duplicate", "skipped"])
        self.assertEqual([r["reason"] for r in result[1:]],
                         ["duplicate_in_request", "duplicate_email", "no_email"])
        for row in result:
            self.assertTrue({"email", "emailKey"}.isdisjoint(row))

    def test_expired_project(self):
        self.project["expired"] = True
        row = bridge.plan_invite_batch([creator(1)], self.project)[0]
        self.assertEqual((row["status"], row["reason"]), ("skipped", "project_expired"))

    def test_existing_invitations_are_not_planned_again(self):
        self.project["history"] = {"C1": "queued", "C2": "sent"}
        result = bridge.plan_invite_batch([creator(1), creator(2), creator(3)], self.project)
        self.assertEqual([r["reason"] for r in result[:2]], ["already_queued", "already_sent"])
        self.assertEqual([r["creatorId"] for r in result if r["status"] == "planned"], ["C3"])

    def test_limit_applies_after_email_deduplication(self):
        rows = [creator(i) for i in range(200)] + [creator(200, emailKey="K0")]
        result = bridge.plan_invite_batch(rows, self.project)
        self.assertEqual(sum(r["status"] == "planned" for r in result), 200)
        self.assertEqual(result[-1]["reason"], "duplicate_email")

    def test_over_limit_blocks_entire_plan(self):
        """201 个有效邮箱必须提示拆批，不能静默保留前 200 个。"""
        result = bridge.plan_invite_batch([creator(i) for i in range(201)], self.project)
        self.assertEqual(len(result), 201)
        self.assertEqual({(r["status"], r["reason"]) for r in result},
                         {("blocked", "batch_limit_exceeded")})

    def test_row_limit_applies_before_deduplication(self):
        rows = [creator(1) for _ in range(1000)]
        result = bridge.plan_invite_batch(rows, self.project)
        self.assertEqual(len(result), 1000)
        self.assertEqual(sum(r["status"] == "planned" for r in result), 1)
        with self.assertRaises(ValueError):
            bridge.plan_invite_batch(rows + [creator(1)], self.project)


class NegotiationTests(unittest.TestCase):
    def setUp(self):
        self.deliverables = [{"deliverableId": "V1"}, {"deliverableId": "V2"}]
        self.items = [{"deliverableId": "V2", "amountMinor": 1250},
                      {"deliverableId": "V1", "amountMinor": 900}]

    def test_matches_by_id_without_reordering_inputs(self):
        self.assertTrue(bridge.check_negotiation_items(self.items, self.deliverables))
        self.assertEqual([item["deliverableId"] for item in self.items], ["V2", "V1"])

    def test_missing_item(self):
        self.assertFalse(bridge.check_negotiation_items(self.items[:1], self.deliverables))

    def test_equal_lengths_can_still_be_misaligned(self):
        for wrong_id in ("V2", "V3"):
            with self.subTest(wrong_id=wrong_id):
                items = [self.items[0], {"deliverableId": wrong_id, "amountMinor": 900}]
                self.assertFalse(bridge.check_negotiation_items(items, self.deliverables))


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.data = json.loads(bridge.DEFAULT_INPUT.read_text(encoding="utf-8"))

    def test_missing_creator_isolated_in_same_batch(self):
        """单个 ID 已不可用时，左右两条仍然要有计划。"""
        self.data["requests"] = [{"requestId": "I03", "tool": "plan_invite_batch",
                                  "params": {"projectId": "P01", "creatorIds": ["C05", "CX", "C01"]}}]
        self.data["receipts"] = []
        results, errors = bridge.run_workflow(self.data)
        self.assertEqual([r["evidence"][0]["code"] for r in results],
                         ["planned", "missing_field", "planned"])
        self.assertEqual(len(errors), 1)
        self.assertIn("I03/P01/2", errors[0]["ref"])

    def test_invalid_arguments_never_reach_tool(self):
        tool = Mock()
        params = {"projectId": "P01", "creatorIds": ["C01"]}
        cases = [("send_invite", params), ("plan_invite_batch", {**params, "email": "alt@example.com"}),
                 ("plan_invite_batch", {**params, "send": True})]
        for key in ("threadVersion", "idempotencyKey"):
            item = {"deliverableId": "V1", "amountMinor": 10}
            cases.append(("draft_negotiation", {"threadId": "T01", "negotiationItems": [item], key: 1}))
            cases.append(("draft_negotiation", {"threadId": "T01", "negotiationItems": [{**item, key: 1}]}))
        for name, args in cases:
            with self.subTest(name=name, args=args):
                request = {"requestId": "R01", "tool": name, "params": args}
                results, errors = bridge.run_workflow({"requests": [request]}, call_tool=tool)
                self.assertEqual(results[0]["category"], "越权拒绝")
                self.assertNotIn("alt@example.com", json.dumps([results, errors]))
        tool.assert_not_called()

    def test_direct_local_call_checks_contract(self):
        platform = bridge.LocalPlatform(self.data, self.fail)
        with self.assertRaises(bridge.Forbidden):
            platform.call_tool("plan_invite_batch", {"projectId": "P01", "creatorIds": ["C01"],
                                                     "email": "alt@example.com"})
        with self.assertRaises(bridge.Forbidden):
            bridge.plan_invite_batch([creator(1, email="alt@example.com")], self.data["projects"][0])

    def test_empty_screen_does_not_invoke_planner(self):
        call = Mock(return_value=[])
        results, errors = bridge.run_workflow({"requests": self.data["requests"][:2]}, call_tool=call)
        self.assertEqual(call.call_count, 1)
        self.assertFalse(errors)
        self.assertEqual(results[1]["evidence"][0]["code"], "empty_selection")

    def test_bad_creator_and_mock_entry_are_isolated(self):
        self.data["mockHttp"].insert(0, {"status": 401})
        del self.data["creators"][0]["avgViews"]
        results, errors = bridge.run_workflow(self.data)
        self.assertEqual([e["ref"] for e in errors[:2]], ["mockHttp/1", "creatorId/1"])
        self.assertIn("I01/P01/1/C05", {r["object_id"] for r in results})
        self.assertIn("S02", {r["object_id"] for r in results})

    def test_duplicate_receipt_and_conflict(self):
        row = self.data["receipts"][0]
        results, _ = bridge.run_workflow({"receipts": [row, row]})
        self.assertEqual(len(results), 1)
        conflict = {**row, "status": "skipped", "reason": "no_email"}
        results, _ = bridge.run_workflow({"receipts": [row, conflict, row]})
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["category"], "需补信息")
        self.assertEqual(results[0]["evidence"][0]["code"], "conflicting_receipt")
        self.assertNotIn("| B07 |", bridge.render_report(results))

    def test_error_isolation_and_recovery(self):
        results, errors = bridge.run_workflow(self.data)
        self.assertEqual([e["code"] for e in errors],
                         ["missing_field", "json_parse_error", "HTTP_429", "HTTP_401", "HTTP_403"])
        self.assertEqual(errors[2]["retry_after_seconds"], 30)
        by_id = {r["object_id"]: r for r in results}
        self.assertEqual(by_id["E03"]["category"], "成本受限")
        self.assertEqual(by_id["E04"]["category"], "越权拒绝")
        self.assertEqual(by_id["E05"]["category"], "越权拒绝")
        self.assertIn("3 人", by_id["S02"]["summary"])
        self.assertEqual(set(r["category"] for r in results), set(bridge.CATEGORIES))

    def test_mock_transport_error_does_not_leak_body_or_headers(self):
        failure = HTTPError("", 429, "PRIVATE_BODY", {"Retry-After": "5", "Other": "PRIVATE_HEADER"}, None)
        call = Mock(side_effect=[failure, ["C05"]])
        requests = [{"requestId": rid, "tool": "screen_creators", "params": {}} for rid in ["A", "B"]]
        results, errors = bridge.run_workflow({"requests": requests}, call_tool=call)
        self.assertNotIn("PRIVATE", json.dumps([results, errors]))
        self.assertEqual(errors[0]["retry_after_seconds"], 5)
        self.assertEqual(results[1]["object_id"], "B")
        self.assertEqual(call.call_count, 2)

    def test_receipts_are_not_plans_or_delivery_confirmations(self):
        results, _ = bridge.run_workflow(self.data)
        report = bridge.render_report(results)
        self.assertIn("| B07 | 1 | 1 | 1 | 0 |", report)
        self.assertNotIn("已发送", report)
        self.assertNotIn("已送达", report)
        self.assertNotIn("emailKey", report)
        by_id = {r["object_id"]: r for r in results}
        self.assertEqual(by_id["I01/P01/1/C05"]["category"], "需人确认")
        self.assertIn("需重试", by_id["B08/1/C05"]["summary"])
        self.assertIn("服务端", by_id["B08/1/C05"]["recommended_next_action"])
        self.assertIn("V4", by_id["T02_check/T02"]["summary"])

    def test_bad_receipt_does_not_hide_later_row(self):
        rows = ["{", {"batchId":"B09","row":1,"creatorId":"C01","status":"skipped"},
                self.data["receipts"][-1]]
        results, errors = bridge.run_workflow({"receipts": rows})
        self.assertEqual([e["code"] for e in errors], ["json_parse_error", "missing_field"])
        self.assertIn("需重试", results[-1]["summary"])

    def test_rerun_is_byte_identical(self):
        with TemporaryDirectory() as folder, redirect_stdout(io.StringIO()):
            output = Path(folder)
            def run():
                self.assertEqual(bridge.main(["--output-dir", folder]), 0)
                return [(output / name).read_bytes() for name in ("report.md", "errors.log")]
            first = run()
            self.assertTrue(all(first))
            self.assertEqual(run(), first)

    def test_invalid_outer_file_returns_failure_without_echo(self):
        with TemporaryDirectory() as folder, redirect_stdout(io.StringIO()):
            src = Path(folder) / "broken.json"
            src.write_text('{"PRIVATE":', encoding="utf-8")
            self.assertEqual(bridge.main(["--fixtures", str(src), "--output-dir", folder]), 1)
            log = (Path(folder) / "errors.log").read_text(encoding="utf-8")
            self.assertEqual(json.loads(log)["code"], "json_parse_error")
            self.assertNotIn("PRIVATE", log)


class WorkflowRegressionTests(unittest.TestCase):
    """模拟平台异常响应，默认样例及正式报告不依赖这些额外数据。"""

    def setUp(self):
        self.ids = ["C05", "C08", "C01"]
        self.rows = [{"row": i, "creatorId": cid, "status": "planned"}
                     for i, cid in enumerate(self.ids, 1)]

    def run_plan(self, rows):
        request = {"requestId": "I03", "tool": "plan_invite_batch",
                   "params": {"projectId": "P01", "creatorIds": self.ids}}
        return bridge.run_workflow({"requests": [request]}, call_tool=Mock(return_value=rows))

    def test_unknown_failure_counts_once_and_keeps_identity(self):
        queued = {"batchId": "B09", "row": 1, "creatorId": "C01", "status": "queued"}
        failed = {"batchId": "B09", "row": 2, "creatorId": "C02",
                  "status": "failed", "reason": "delivery_error"}
        results, errors = bridge.run_workflow({"receipts": [queued, failed, failed]})
        report = bridge.render_report(results)
        self.assertIn("| B09 | 1 | 0 | 0 | 1 |", report)
        self.assertEqual(len(results), 2)
        failure = results[1]
        self.assertEqual(failure["object_id"], "B09/2/C02")
        self.assertEqual(failure["evidence"], [
            {"ref": "B09/2", "source": "platform", "code": "failed/unknown_reason"}])
        self.assertEqual(errors, failure["evidence"])
        self.assertEqual(failure["category"], "需补信息")
        self.assertIn("人工", failure["recommended_next_action"])
        self.assertNotIn("delivery_error", json.dumps([results, errors]))

    def test_missing_or_untrusted_reason_is_not_echoed(self):
        row = {"batchId": "B09", "row": 1, "creatorId": "C01", "status": "failed"}
        for change in ({}, {"reason": "PRIVATE@example.com"}, {"reason": ["PRIVATE"]}):
            with self.subTest(change=change):
                results, errors = bridge.run_workflow({"receipts": [{**row, **change}]})
                self.assertIn("| B09 | 0 | 0 | 0 | 1 |", bridge.render_report(results))
                self.assertNotIn("PRIVATE", json.dumps([results, errors]))
                self.assertNotIn("需重试", results[0]["summary"])

    def test_partial_plan_keeps_valid_rows_and_pauses_confirmation(self):
        results, errors = self.run_plan([self.rows[0], self.rows[2]])
        self.assertEqual([r["object_id"] for r in results],
                         ["I03/P01/1/C05", "I03/P01/2/C08", "I03/P01/3/C01"])
        self.assertEqual([r["evidence"][0]["code"] for r in results],
                         ["planned", "missing_row", "planned"])
        self.assertEqual([e["ref"] for e in errors], ["I03/P01/2/C08"])
        for i in (0, 2):
            self.assertEqual(results[i]["category"], "需补信息")
            self.assertIn("暂停", results[i]["recommended_next_action"])

    def test_reordered_plan_restores_input_order_with_repeated_creator(self):
        self.ids[2] = self.ids[0]
        self.rows[2].update(creatorId=self.ids[0], status="duplicate", reason="duplicate_in_request")
        results, errors = self.run_plan(self.rows[::-1])
        self.assertFalse(errors)
        self.assertEqual([r["object_id"] for r in results],
                         ["I03/P01/1/C05", "I03/P01/2/C08", "I03/P01/3/C05"])
        self.assertEqual([r["evidence"][0]["code"] for r in results],
                         ["planned", "planned", "duplicate/duplicate_in_request"])
        self.assertEqual(results[0]["category"], "需人确认")

    def test_duplicate_or_wrong_creator_cannot_replace_requested_row(self):
        wrong = {**self.rows[1], "creatorId": "C99"}
        for middle in ([wrong], [self.rows[1], wrong], [self.rows[1], self.rows[1]]):
            with self.subTest(middle=middle):
                results, errors = self.run_plan([self.rows[0], *middle, self.rows[2]])
                self.assertEqual([e["ref"] for e in errors], ["I03/P01/2/C08"])
                self.assertEqual([r["evidence"][0]["code"] for r in results],
                                 ["planned", "conflicting_row", "planned"])
                self.assertNotIn("C99", bridge.render_report(results))
                self.assertNotIn("需人确认", [r["category"] for r in results])

    def test_invalid_extra_row_never_overwrites_a_valid_row(self):
        for row in (None, {}, {"row": True}, {"row": 0}, {"row": 4}, {"row": "2"}):
            with self.subTest(row=row):
                results, errors = self.run_plan([row, *self.rows])
                valid = [r for r in results if r["evidence"][0]["code"] == "planned"]
                self.assertEqual(len(valid), 3)
                self.assertEqual(len(errors), 1)
                self.assertTrue(all(r["category"] == "需补信息" for r in valid))

    def test_reused_screen_id_invalidates_old_selection_before_call(self):
        data = json.loads(bridge.DEFAULT_INPUT.read_text(encoding="utf-8"))
        first, invite = data["requests"][:2]
        platform = bridge.LocalPlatform(data, self.fail)
        for params in ({"region": "JP"}, '{"region":', {"region": "US"}):
            with self.subTest(params=params):
                tool = Mock(wraps=platform.call_tool)
                requests = [first, {**first, "params": params}, invite,
                            {**first, "requestId": "S03"},
                            {**invite, "requestId": "I03", "fromScreen": "S03"}]
                results, errors = bridge.run_workflow({"requests": requests}, call_tool=tool)
                self.assertEqual([e["code"] for e in errors], ["duplicate_request_id", "screen_unavailable"])
                self.assertEqual([c.args[0] for c in tool.call_args_list],
                                 ["screen_creators", "screen_creators", "plan_invite_batch"])
                self.assertEqual(results[2]["object_id"], "I01")
                self.assertEqual(results[2]["category"], "需补信息")
                self.assertIn("I03/P01/1/C05", [r["object_id"] for r in results])

    def test_failed_screen_cannot_fall_back_to_another_screen(self):
        data = json.loads(bridge.DEFAULT_INPUT.read_text(encoding="utf-8"))
        first, invite = data["requests"][:2]
        data["requests"] = [first, {**first, "requestId": "S03", "params": {"region": "JP"}},
                            {**invite, "fromScreen": "S03"}]
        data["receipts"] = []
        results, errors = bridge.run_workflow(data)
        self.assertEqual([e["code"] for e in errors], ["HTTP_403", "screen_unavailable"])
        self.assertEqual([r["object_id"] for r in results], ["S01", "S03", "I01"])

    def run_draft(self, aligned, expected):
        items = [{"deliverableId": v, "amountMinor": 100} for v in ("V1", "V2")]
        request = {"requestId": "T", "tool": "draft_negotiation",
                   "params": {"threadId": "T01", "negotiationItems": items}}
        tool = Mock(return_value={"aligned": aligned, "expected": expected})
        results, errors = bridge.run_workflow({"requests": [request]}, call_tool=tool)
        if results[0]["evidence"][0]["code"] == "items_conflict":
            self.assertEqual(errors, results[0]["evidence"])
        return results[0]

    def test_aligned_flag_cannot_override_wrong_items(self):
        result = self.run_draft(True, ["V1", "V9"])
        self.assertEqual(result["evidence"][0]["code"], "items_conflict")
        self.assertEqual(result["category"], "需补信息")
        self.assertIn("缺少 V9", result["summary"])
        self.assertIn("多出 V2", result["summary"])
        self.assertIn("冲突", result["summary"])
        self.assertLess(result["confidence"], 1)
        self.assertIn("人工", result["recommended_next_action"])

    def test_reverse_conflict_and_duplicate_expected_ids(self):
        for aligned, ids in ((False, ["V2", "V1"]), (True, ["V1", "V2", "V2"])):
            with self.subTest(aligned=aligned, ids=ids):
                result = self.run_draft(aligned, ids)
                self.assertEqual(result["category"], "需补信息")
                self.assertLess(result["confidence"], 1)
                self.assertIn("冲突", result["summary"])
        self.assertEqual(self.run_draft(True, ["V2", "V1"])["category"], "需人确认")

    def test_malformed_draft_response_is_not_accepted(self):
        for aligned, ids in ((True, "V1"), (True, {"V1": 1, "V2": 2}), (1, ["V1", "V2"])):
            with self.subTest(aligned=aligned, ids=ids):
                result = self.run_draft(aligned, ids)
                self.assertEqual(result["category"], "需补信息")
                self.assertEqual(result["evidence"][0]["code"], "invalid_data")


if __name__ == "__main__":
    unittest.main()

"""离线清单 / 章版撤回 / 终端领单回执的领域层测试。

覆盖需求中的全部关键不变量：
- 按产品线 + 章号 + 原文版本号发布完整清单，每章至多一版、跨线拒绝、
  发布后编辑原文不影响已发布清单；
- 永久撤回立即退出清单、禁止再发布与下载；普通换版后未撤回旧版可重发；
- 终端登记幂等、产品线绑定、进度不重置；
- 请求号幂等返回原单，清单或确认变化后返回 request_expired；
- 单号全局唯一且对终端递增；正文省略 / 明确删除的可能状态推理；
- 重复、乱序、跨终端回执的安全性；
- 撤回影响分析的「可能持有」DP 与结案标准；
- 撤回与并发领单的线性一致。
"""

import os
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor

from manual_service.store import (
    ConflictError,
    ManualError,
    NotFoundError,
    Store,
)


def make_line_store() -> tuple[Store, str, str, str]:
    """建一条产品线 line-a 的章节 c1，并启用校订产生 v1/v2 两个原文版本。

    v1 正文 ``WRONG-v1``（后来的错版），v2 正文 ``RIGHT-v2``（正确换版）。
    """
    store = Store()
    store.create_chapter("c1", "第1章", "line-a", "WRONG-v1")
    rev1 = store.enable_collaboration("c1")["current_revision_id"]
    store.submit_edit(
        "c1", base_revision=rev1,
        ops=[{"start": 0, "end": 8, "text": "RIGHT-v2"}],
        author="editor")
    revisions = store.list_revisions("c1")["revisions"]
    rev2 = revisions[-1]["revision_id"]
    return store, rev1, rev2, "line-a"


def publish_v1(store: Store, line: str = "line-a",
               chapter: str = "c1") -> dict:
    return store.publish_manifest(
        product_line=line,
        entries=[{"chapter_id": chapter, "version": 1}])


def publish_v2(store: Store, line: str = "line-a",
               chapter: str = "c1") -> dict:
    return store.publish_manifest(
        product_line=line,
        entries=[{"chapter_id": chapter, "version": 2}])


class ManifestPublishingTest(unittest.TestCase):
    def test_selects_existing_revision_versions_and_pins_content(self):
        store, rev1, rev2, line = make_line_store()
        # 用 revision_id 选稿
        pub = store.publish_manifest(product_line=line, entries=[
            {"chapter_id": "c1", "revision_id": rev1}])
        self.assertEqual(pub["entry_count"], 1)
        entry = pub["entries"][0]
        self.assertEqual(entry["source_version"], 1)
        self.assertEqual(entry["revision_id"], rev1)
        self.assertEqual(entry["content"], "WRONG-v1")
        self.assertEqual(entry["edition_key"], "c1#v1")

        # 编辑继续校订原文（产生 v3）不改变已发布清单
        store.submit_edit(
            "c1", base_revision=rev2,
            ops=[{"start": 0, "end": 8, "text": "EDITED-v3"}])
        current = store.current_manifest(line)
        self.assertEqual(current["entries"][0]["content"], "WRONG-v1")
        self.assertEqual(current["entries"][0]["source_version"], 1)

        # 新发布选择 v2 后，清单正文切换为 v2 快照
        pub2 = publish_v2(store)
        self.assertEqual(pub2["entries"][0]["content"], "RIGHT-v2")
        self.assertEqual(store.current_manifest(line)["entries"][0][
                             "content"], "RIGHT-v2")

    def test_each_chapter_at_most_one_version_per_manifest(self):
        store, _, _, line = make_line_store()
        with self.assertRaises(ConflictError) as ctx:
            store.publish_manifest(product_line=line, entries=[
                {"chapter_id": "c1", "version": 1},
                {"chapter_id": "c1", "version": 2}])
        self.assertEqual(ctx.exception.code,
                         "duplicate_chapter_in_manifest")

    def test_cannot_select_other_product_line_versions(self):
        store, _, _, _ = make_line_store()
        store.create_chapter("c2", "第2章", "line-b", "B 正文")
        # line-a 的清单不能选 line-b 的章
        with self.assertRaises(ConflictError) as ctx:
            store.publish_manifest(product_line="line-a", entries=[
                {"chapter_id": "c2"}])
        self.assertEqual(ctx.exception.code, "product_line_mismatch")
        # 章不存在
        with self.assertRaises(NotFoundError) as ctx2:
            store.publish_manifest(product_line="line-a", entries=[
                {"chapter_id": "ghost", "version": 1}])
        self.assertEqual(ctx2.exception.code, "chapter_not_found")
        # 版本号不存在
        with self.assertRaises(NotFoundError) as ctx3:
            store.publish_manifest(product_line="line-a", entries=[
                {"chapter_id": "c1", "version": 99}])
        self.assertEqual(ctx3.exception.code, "source_version_not_found")

    def test_manifest_requires_entries_and_chapter_id(self):
        store, _, _, line = make_line_store()
        with self.assertRaises(ManualError) as ctx:
            store.publish_manifest(product_line=line, entries=[])
        self.assertEqual(ctx.exception.code, "empty_manifest")
        with self.assertRaises(ManualError) as ctx2:
            store.publish_manifest(product_line=line, entries=[
                {"version": 1}])
        self.assertEqual(ctx2.exception.code, "missing_field")
        with self.assertRaises(ManualError) as ctx3:
            store.publish_manifest(product_line="", entries=[
                {"chapter_id": "c1"}])
        self.assertEqual(ctx3.exception.code, "missing_field")

    def test_plain_chapter_without_collaboration_gets_version_one(self):
        store = Store()
        store.create_chapter("c0", "普通章", "line-z", "朴素正文")
        pub = store.publish_manifest(
            product_line="line-z", entries=[{"chapter_id": "c0"}])
        entry = pub["entries"][0]
        self.assertEqual(entry["source_version"], 1)
        self.assertIsNone(entry["revision_id"])
        self.assertEqual(entry["content"], "朴素正文")

    def test_manifest_history_and_listing(self):
        store, _, _, line = make_line_store()
        publish_v1(store)
        publish_v2(store)
        listing = store.list_manifests(line)
        self.assertEqual(listing["count"], 2)
        self.assertEqual([m["version"] for m in listing["manifests"]],
                         [1, 2])
        latest_id = listing["manifests"][-1]["manifest_id"]
        self.assertEqual(store.get_manifest(latest_id)["manifest_id"],
                         latest_id)
        with self.assertRaises(NotFoundError):
            store.get_manifest("mf_nope")


class WithdrawalTest(unittest.TestCase):
    def test_withdraw_current_edition_removes_it_and_blocks_everything(self):
        store, _, _, line = make_line_store()
        pub = publish_v1(store)
        edition_id = pub["entries"][0]["edition_id"]

        report = store.withdraw_edition(
            chapter_id="c1", version=1, reason="错版手册")
        self.assertEqual(report["error"] if "error" in report else
                         report["withdrawal_id"].startswith("wd_"), True)
        self.assertEqual(report["chapter_id"], "c1")
        self.assertEqual(report["edition_key"], "c1#v1")
        self.assertEqual(report["reason"], "错版手册")
        self.assertEqual(report["summary"]["affected_terminals"], 0)

        # 立即退出当前有效清单
        current = store.current_manifest(line)
        self.assertEqual(current["entries"], [])
        self.assertEqual(current["entry_count"], 0)

        # 后续不能再发布该版
        with self.assertRaises(ConflictError) as ctx:
            publish_v1(store)
        self.assertEqual(ctx.exception.code, "edition_withdrawn")
        self.assertEqual(ctx.exception.http_status, 409)
        # 也不能从离线分发接口下载
        with self.assertRaises(ManualError) as ctx2:
            store.get_edition_content(edition_id)
        self.assertEqual(ctx2.exception.code, "edition_withdrawn")
        self.assertEqual(ctx2.exception.http_status, 410)
        with self.assertRaises(ManualError) as ctx3:
            store.get_edition_content_by_ref(line, "c1", 1)
        self.assertEqual(ctx3.exception.code, "edition_withdrawn")

    def test_normal_replacement_old_unwithdrawn_can_be_republished(self):
        store, _, _, line = make_line_store()
        publish_v1(store)          # 错版 v1 首次发布
        publish_v2(store)          # 普通换版到正确 v2
        # 旧版 v1 未撤回 -> 仍可重新发布
        repub = store.publish_manifest(product_line=line, entries=[
            {"chapter_id": "c1", "version": 1}])
        self.assertEqual(repub["entries"][0]["content"], "WRONG-v1")
        # 撤回 v1 后，v2 仍可发布，v1 永久不可
        store.withdraw_edition(chapter_id="c1", version=1)
        publish_v2(store)  # 不抛异常
        with self.assertRaises(ConflictError):
            publish_v1(store)

    def test_repeated_withdrawal_is_idempotent(self):
        store, _, _, _ = make_line_store()
        publish_v1(store)
        first = store.withdraw_edition(chapter_id="c1", version=1)
        second = store.withdraw_edition(chapter_id="c1", version=1,
                                        reason="再撤一次")
        self.assertEqual(first["withdrawal_id"], second["withdrawal_id"])
        self.assertEqual(store.list_withdrawals()["count"], 1)

    def test_withdrawal_by_edition_id_and_unknown_target(self):
        store, _, _, _ = make_line_store()
        pub = publish_v1(store)
        eid = pub["entries"][0]["edition_id"]
        report = store.withdraw_edition(edition_id=eid)
        self.assertEqual(report["edition_id"], eid)
        with self.assertRaises(NotFoundError) as ctx:
            store.withdraw_edition(edition_id="edt_nope")
        self.assertEqual(ctx.exception.code, "edition_not_found")
        with self.assertRaises(NotFoundError):
            store.withdraw_edition(chapter_id="ghost", version=1)


class SkipIntermediateOrdersTest(unittest.TestCase):
    def test_applying_only_latest_order_after_skipping_middle_orders_converges(self):
        """终端跳过中间单、只应用单号最大的那张对账单，本地仍恰好得到
        最新清单；随后回执足以排除被撤回的旧错版。"""
        store = Store()
        store.create_chapter("c1", "第1章", "L", "V1-BODY")
        rev1 = store.enable_collaboration("c1")["current_revision_id"]
        store.submit_edit("c1", base_revision=rev1,
                          ops=[{"start": 0, "end": 7, "text": "V2-BODY"}])
        revs = store.list_revisions("c1")["revisions"]
        rev2 = revs[-1]["revision_id"]
        store.submit_edit("c1", base_revision=rev2,
                          ops=[{"start": 0, "end": 7, "text": "V3-BODY"}])

        store.publish_manifest(product_line="L",
                               entries=[{"chapter_id": "c1", "version": 1}])
        store.register_terminal("t-skip", "L")
        o1 = store.pull_order("t-skip", "r1")  # c1#v1
        self.assertEqual(o1["installs"][0]["content"], "V1-BODY")

        store.publish_manifest(product_line="L",
                               entries=[{"chapter_id": "c1", "version": 2}])
        o2 = store.pull_order("t-skip", "r2")  # c1#v2
        self.assertEqual(o2["installs"][0]["content"], "V2-BODY")

        store.publish_manifest(product_line="L",
                               entries=[{"chapter_id": "c1", "version": 3}])
        o3 = store.pull_order("t-skip", "r3")  # c1#v3
        self.assertEqual(o3["installs"][0]["content"], "V3-BODY")
        # 前三张单里 o3 的正文必须完整下发（服务端无法确认终端跳过了哪些）
        self.assertFalse(o3["installs"][0]["content_omitted"])

        # 终端跳过 o1/o2，只原子应用 o3（模拟本地状态直接变为 v3）
        local = {"c1": o3["installs"][0]["edition_key"]}
        local_no = o3["order_no"]
        self.assertEqual(local, {"c1": "c1#v3"})
        self.assertEqual(local_no, o3["order_no"])
        store.submit_receipt("t-skip", o3["order_no"])

        # 撤回最早的错版 v1：该终端凭 o3 回执已不可能持有 v1 -> 已清除
        wd = store.withdraw_edition(chapter_id="c1", version=1)
        row = wd["terminals"][0]
        self.assertEqual(row["terminal_id"], "t-skip")
        self.assertEqual(row["status"], "cleared")
        self.assertEqual(row["exposure_order_nos"], [o1["order_no"]])
        self.assertEqual(row["clear_evidence_order_nos"],
                         [o3["order_no"]])


class TerminalRegistrationTest(unittest.TestCase):
    def test_register_then_reregister_is_idempotent_and_keeps_progress(self):
        store, _, _, line = make_line_store()
        publish_v1(store)
        reg = store.register_terminal("t1", line, name="一号终端")
        self.assertFalse(reg["already_registered"])
        self.assertEqual(reg["confirmed_order_no"], 0)

        order = store.pull_order("t1", "req-1")
        store.submit_receipt("t1", order["order_no"])

        again = store.register_terminal(terminal_id="t1", product_line=line)
        self.assertTrue(again["already_registered"])
        self.assertEqual(again["order_nos"], [order["order_no"]])
        self.assertEqual(again["confirmed_order_no"], order["order_no"])
        # 重复登记没有重置安装进度
        detail = store.get_terminal("t1")
        self.assertEqual(detail["confirmed_order_no"], order["order_no"])
        self.assertEqual(len(detail["orders"]), 1)

    def test_terminal_bound_to_one_product_line(self):
        store, _, _, _ = make_line_store()
        store.register_terminal("t1", "line-a")
        with self.assertRaises(ConflictError) as ctx:
            store.register_terminal("t1", "line-b")
        self.assertEqual(ctx.exception.code, "terminal_line_mismatch")

    def test_pull_requires_registration_and_request_id(self):
        store, _, _, line = make_line_store()
        publish_v1(store)
        with self.assertRaises(NotFoundError) as ctx:
            store.pull_order("ghost", "r1")
        self.assertEqual(ctx.exception.code, "terminal_not_found")
        store.register_terminal("t1", line)
        with self.assertRaises(ManualError) as ctx2:
            store.pull_order("t1", "")
        self.assertEqual(ctx2.exception.code, "missing_field")


class OrderProtocolTest(unittest.TestCase):
    def setUp(self):
        self.store, self.rev1, self.rev2, self.line = make_line_store()
        publish_v1(self.store)

    def test_order_numbers_global_unique_and_increasing_per_terminal(self):
        self.store.register_terminal("t1", self.line)
        self.store.register_terminal("t2", self.line)
        o_t1_a = self.store.pull_order("t1", "a")
        o_t2_a = self.store.pull_order("t2", "a")
        o_t1_b = self.store.pull_order("t1", "b")
        self.assertLess(o_t1_a["order_no"], o_t2_a["order_no"])
        self.assertLess(o_t2_a["order_no"], o_t1_b["order_no"])
        # 对同一终端严格递增
        self.assertEqual(self.store.get_terminal("t1")["order_nos"],
                         [o_t1_a["order_no"], o_t1_b["order_no"]])
        # 单号全局唯一
        nos = [o_t1_a["order_no"], o_t2_a["order_no"], o_t1_b["order_no"]]
        self.assertEqual(len(set(nos)), 3)

    def test_same_request_replay_returns_identical_original_order(self):
        self.store.register_terminal("t1", self.line)
        first = self.store.pull_order("t1", "req-fixed")
        second = self.store.pull_order("t1", "req-fixed")
        self.assertTrue(second["replayed"])
        self.assertEqual(second["order_no"], first["order_no"])
        self.assertEqual(second["installs"], first["installs"])
        self.assertEqual(second["deletes"], first["deletes"])
        self.assertFalse(first["replayed"])

    def test_replay_expires_when_manifest_changes(self):
        self.store.register_terminal("t1", self.line)
        first = self.store.pull_order("t1", "req-1")
        publish_v2(self.store)  # 清单变化
        with self.assertRaises(ManualError) as ctx:
            self.store.pull_order("t1", "req-1")
        self.assertEqual(ctx.exception.code, "request_expired")
        self.assertEqual(ctx.exception.http_status, 409)
        self.assertTrue(ctx.exception.details["expired"])
        # 新请求号领到新单
        nxt = self.store.pull_order("t1", "req-2")
        self.assertGreater(nxt["order_no"], first["order_no"])
        self.assertEqual(nxt["installs"][0]["source_version"], 2)
        self.assertEqual(nxt["installs"][0]["content"], "RIGHT-v2")

    def test_replay_expires_after_latest_confirmation_changes(self):
        self.store.register_terminal("t1", self.line)
        first = self.store.pull_order("t1", "req-1")
        self.store.submit_receipt("t1", first["order_no"])
        with self.assertRaises(ManualError) as ctx:
            self.store.pull_order("t1", "req-1")
        self.assertEqual(ctx.exception.code, "request_expired")

    def test_content_omitted_only_when_all_possible_states_target(self):
        self.store.register_terminal("t1", self.line)
        o1 = self.store.pull_order("t1", "r1")
        self.assertFalse(o1["installs"][0]["content_omitted"])
        self.assertEqual(o1["installs"][0]["content"], "WRONG-v1")
        # 未回执时可能本地为空 -> 下一单仍须重发正文
        o2 = self.store.pull_order("t1", "r2")
        self.assertFalse(o2["installs"][0]["content_omitted"])
        self.assertIsNotNone(o2["installs"][0]["content"])
        # 回执 o1 证明该终端已装上 v1 -> 所有可能状态都是 v1 -> 省略正文
        self.store.submit_receipt("t1", o1["order_no"])
        o3 = self.store.pull_order("t1", "r3")
        install = o3["installs"][0]
        self.assertTrue(install["content_omitted"])
        self.assertIsNone(install["content"])
        self.assertEqual(install["edition_key"], "c1#v1")
        self.assertEqual(o3["deletes"], [])

    def test_removed_chapter_possibly_present_gets_explicit_delete(self):
        self.store.register_terminal("t1", self.line)
        o1 = self.store.pull_order("t1", "r1")  # 安装 c1@v1
        self.assertEqual(o1["deletes"], [])
        # 撤回当前清单中的 v1 -> 有效清单不再含 c1
        wd = self.store.withdraw_edition(chapter_id="c1", version=1)
        marker = wd["order_seq_at_withdrawal"]
        o2 = self.store.pull_order("t1", "r2")
        self.assertEqual(o2["installs"], [])
        self.assertIn("c1", o2["deletes"])
        # 撤回后签出的单不可能携带被撤回版正文
        for no, order in self.store.offline.orders.items():
            carries_w = any(i.edition_key == "c1#v1"
                            for i in order.installs)
            if no > marker:
                self.assertFalse(carries_w)

    def test_order_with_empty_catalog_is_reconciliation_noop(self):
        store = Store()
        store.create_chapter("c9", "章9", "line-empty", "x")
        store.publish_manifest(product_line="line-empty",
                               entries=[{"chapter_id": "c9"}])
        store.withdraw_edition(chapter_id="c9", version=1)
        store.register_terminal("t", "line-empty")
        order = store.pull_order("t", "r")
        self.assertEqual(order["installs"], [])
        self.assertEqual(order["deletes"], [])


class ReceiptTest(unittest.TestCase):
    def setUp(self):
        self.store, _, _, line = make_line_store()
        publish_v1(self.store)
        self.store.register_terminal("t1", line)
        self.store.register_terminal("t2", line)
        self.o_t1 = self.store.pull_order("t1", "r1")
        self.o_t2 = self.store.pull_order("t2", "r1")

    def test_cannot_confirm_other_terminal_order(self):
        with self.assertRaises(ManualError) as ctx:
            self.store.submit_receipt("t1", self.o_t2["order_no"])
        self.assertEqual(ctx.exception.code, "order_terminal_mismatch")
        self.assertEqual(ctx.exception.http_status, 403)

    def test_unknown_order_receipt_404(self):
        with self.assertRaises(NotFoundError) as ctx:
            self.store.submit_receipt("t1", 999999)
        self.assertEqual(ctx.exception.code, "order_not_found")

    def test_duplicate_receipt_idempotent_and_progress_monotonic(self):
        first = self.store.submit_receipt("t1", self.o_t1["order_no"])
        self.assertFalse(first["duplicate"])
        self.assertEqual(first["confirmed_order_no"],
                         self.o_t1["order_no"])
        dup = self.store.submit_receipt("t1", self.o_t1["order_no"])
        self.assertTrue(dup["duplicate"])
        self.assertEqual(dup["confirmed_order_no"],
                         self.o_t1["order_no"])
        # 再签一张更大的单并回执
        o2 = self.store.pull_order("t1", "r2")
        self.store.submit_receipt("t1", o2["order_no"])
        # 乱序补交旧单回执（这里 o_t1 已回执过；换一张未回执的旧单）
        o3 = self.store.pull_order("t1", "r3")
        self.store.submit_receipt("t1", o3["order_no"])
        late = self.store.submit_receipt("t1", self.o_t1["order_no"])
        self.assertTrue(late["duplicate"])
        self.assertEqual(late["confirmed_order_no"], o3["order_no"])

    def test_late_receipt_for_old_order_still_accepted(self):
        # t1 的第二张单先回执，第一张单的回执迟交
        o2 = self.store.pull_order("t1", "r2")
        self.store.submit_receipt("t1", o2["order_no"])
        late = self.store.submit_receipt("t1", self.o_t1["order_no"])
        self.assertFalse(late["duplicate"])
        self.assertEqual(late["order_no"], self.o_t1["order_no"])
        # 进度不倒退
        self.assertEqual(
            self.store.get_terminal("t1")["confirmed_order_no"],
            o2["order_no"])
        # 但回执集合里两张单都在（影响分析会把旧单视为已应用）
        detail = self.store.get_terminal("t1")
        receipt_nos = sorted(r["order_no"] for r in detail["receipts"])
        self.assertEqual(receipt_nos,
                         [self.o_t1["order_no"], o2["order_no"]])


class WithdrawalImpactTest(unittest.TestCase):
    def setUp(self):
        self.store, self.rev1, self.rev2, self.line = make_line_store()
        publish_v1(self.store)  # 当前清单 = 错版 c1@v1

    def _withdraw_wrong(self):
        return self.store.withdraw_edition(
            chapter_id="c1", version=1, reason="错版手册撤回")

    def test_lost_receipt_terminal_is_pending(self):
        self.store.register_terminal("t-lost", self.line)
        self.store.pull_order("t-lost", "r1")  # 已下载安装但回执丢失
        report = self._withdraw_wrong()
        self.assertEqual(report["summary"]["affected_terminals"], 1)
        self.assertEqual(report["summary"]["pending_clear"], 1)
        self.assertEqual(report["summary"]["cleared"], 0)
        row = report["terminals"][0]
        self.assertEqual(row["terminal_id"], "t-lost")
        self.assertEqual(row["status"], "pending_clear")
        self.assertTrue(row["pending_clear"])
        self.assertEqual(row["status_zh"], "待清除")
        self.assertEqual(row["exposure_order_nos"], [1])

    def test_receipt_of_wrong_order_keeps_pending(self):
        self.store.register_terminal("t-acked", self.line)
        o = self.store.pull_order("t-acked", "r1")
        self.store.submit_receipt("t-acked", o["order_no"])
        report = self._withdraw_wrong()
        row = report["terminals"][0]
        self.assertEqual(row["status"], "pending_clear")
        self.assertIn(o["order_no"], row["receipt_order_nos"])

    def test_issued_clear_order_without_receipt_cannot_close(self):
        self.store.register_terminal("t-clear-issued", self.line)
        self.store.pull_order("t-clear-issued", "r1")  # 错版单
        wd = self._withdraw_wrong()
        clear_order = self.store.pull_order("t-clear-issued", "r2")
        self.assertIn("c1", clear_order["deletes"])
        # 只签发了清除单、没有回执 -> 仍待清除
        report = self.store.withdrawal_report(wd["withdrawal_id"])
        row = report["terminals"][0]
        self.assertEqual(row["status"], "pending_clear")
        self.assertNotIn(clear_order["order_no"], row["receipt_order_nos"])

    def test_clear_receipt_closes_case(self):
        self.store.register_terminal("t-cleared", self.line)
        wrong = self.store.pull_order("t-cleared", "r1")
        wd = self._withdraw_wrong()
        clear_order = self.store.pull_order("t-cleared", "r2")
        self.store.submit_receipt("t-cleared", clear_order["order_no"])
        report = self.store.withdrawal_report(wd["withdrawal_id"])
        self.assertEqual(report["summary"]["pending_clear"], 0)
        self.assertEqual(report["summary"]["cleared"], 1)
        row = report["terminals"][0]
        self.assertEqual(row["status"], "cleared")
        self.assertTrue(row["cleared"])
        self.assertEqual(row["status_zh"], "已清除")
        self.assertIn(clear_order["order_no"],
                      row["clear_evidence_order_nos"])
        # 错版单的回执（若有）不影响：清除单是更晚的强制应用
        self.store.submit_receipt("t-cleared", wrong["order_no"])
        report2 = self.store.withdrawal_report(wd["withdrawal_id"])
        self.assertEqual(report2["terminals"][0]["status"], "cleared")

    def test_old_receipt_insufficient_when_later_wrong_order_possible(self):
        """需求明示例外：收到一个旧回执后，仍可能装上后来重新发布的错版，
        不能结案。"""
        store = self.store  # setUp 后当前清单 M0 = c1@v1（错版 W）
        store.register_terminal("t tricky", self.line)
        o_w1 = store.pull_order("t tricky", "r1")  # 早期 W v1
        self.assertEqual(o_w1["installs"][0]["edition_key"], "c1#v1")
        # 普通换版到正确 v2
        publish_v2(store)
        o_right = store.pull_order("t tricky", "r2")  # 正确 v2 正文
        self.assertEqual(o_right["installs"][0]["content"], "RIGHT-v2")
        store.submit_receipt("t tricky", o_right["order_no"])  # 旧的正确回执
        # 普通换版后旧版 v1 仍可重新发布 -> 又签出一张 W 单（未回执）
        publish_v1(store)
        o_w2 = store.pull_order("t tricky", "r3")
        self.assertEqual(o_w2["installs"][0]["edition_key"], "c1#v1")

        wd = store.withdraw_edition(chapter_id="c1", version=1)
        row = wd["terminals"][0]
        self.assertEqual(row["status"], "pending_clear")
        self.assertIn("c1#v1", row["possible_chapter_states"])
        self.assertEqual(set(row["exposure_order_nos"]),
                         {o_w1["order_no"], o_w2["order_no"]})

        # 即使补交 o_w2 的回执（证明装上了错版），仍是待清除
        store.submit_receipt("t tricky", o_w2["order_no"])
        rep = store.withdrawal_report(wd["withdrawal_id"])
        self.assertEqual(rep["terminals"][0]["status"], "pending_clear")

        # 重连领单得到正确的删除/换版指令并回执 -> 结案
        fix = store.pull_order("t tricky", "r4")
        # 当前清单在撤回后为空（最后一次发布是 v1，被撤回过滤）-> 删除 c1
        self.assertIn("c1", fix["deletes"])
        store.submit_receipt("t tricky", fix["order_no"])
        rep = store.withdrawal_report(wd["withdrawal_id"])
        self.assertEqual(rep["summary"]["cleared"], 1)
        self.assertEqual(rep["terminals"][0]["status"], "cleared")

    def test_replaced_by_correct_version_receipt_clears_old_w_without_delete(self):
        """撤回的是已被普通换版取代的旧错版：终端确认过正确 v2 即算清除。"""
        store = self.store  # 当前 M0 = c1@v1（W）
        store.register_terminal("t-ok", self.line)
        o_w = store.pull_order("t-ok", "r1")   # 先拿到过 W v1
        publish_v2(store)                     # 普通换版到正确 v2
        o_v2 = store.pull_order("t-ok", "r2")  # 拿到正确 v2 正文
        self.assertEqual(o_v2["installs"][0]["content"], "RIGHT-v2")
        store.submit_receipt("t-ok", o_v2["order_no"])
        wd = store.withdraw_edition(chapter_id="c1", version=1)
        row = wd["terminals"][0]
        self.assertEqual(row["status"], "cleared")
        self.assertEqual(row["exposure_order_nos"], [o_w["order_no"]])

    def test_terminals_without_w_exposure_not_listed_and_line_scoped(self):
        store = self.store
        store.register_terminal("t-a", self.line)
        store.pull_order("t-a", "r1")  # 涉及 W
        # 另一条产品线的终端永远拿不到 line-a 的章版
        store.create_chapter("c2", "第2章", "line-b", "B")
        store.publish_manifest(product_line="line-b",
                               entries=[{"chapter_id": "c2"}])
        store.register_terminal("t-b", "line-b")
        store.pull_order("t-b", "r1")
        # 登记在同线但撤回后才领单的终端不涉及 W
        store.withdraw_edition(chapter_id="c1", version=1)
        store.register_terminal("t-late", self.line)
        store.pull_order("t-late", "r1")

        report = store.withdrawal_report(
            list(store.offline.withdrawals)[0])
        ids = {r["terminal_id"] for r in report["terminals"]}
        self.assertEqual(ids, {"t-a"})

        # 状态过滤
        pending = store.withdrawal_report(
            report["withdrawal_id"], status_filter="pending_clear")
        self.assertEqual([r["terminal_id"] for r in pending["terminals"]],
                         ["t-a"])

    def test_report_404_for_unknown_withdrawal(self):
        with self.assertRaises(NotFoundError):
            self.store.withdrawal_report("wd_nope")


class ConcurrentWithdrawalTest(unittest.TestCase):
    def test_pull_and_withdraw_concurrency_is_linearizable(self):
        store, _, _, line = make_line_store()
        publish_v1(store)
        for i in range(12):
            store.register_terminal(f"t{i}", line)

        barrier = threading.Barrier(17)
        errors: list[BaseException] = []
        holder: dict[str, dict] = {}

        def puller(i: int) -> None:
            try:
                barrier.wait(timeout=10)
                for k in range(6):
                    store.pull_order(
                        terminal_id=f"t{i % 12}",
                        request_id=f"p-{i}-{k}-{uuid.uuid4().hex[:8]}")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        def withdrawer() -> None:
            try:
                barrier.wait(timeout=10)
                holder["report"] = store.withdraw_edition(
                    chapter_id="c1", version=1, reason="并发撤回")
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=puller, args=(i,))
                   for i in range(16)]
        threads.append(threading.Thread(target=withdrawer))
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=30)
        self.assertEqual(errors, [])
        self.assertIn("report", holder)

        wd = holder["report"]
        marker = wd["order_seq_at_withdrawal"]
        # 线性一致不变量：携带 W 正文/标记的单单号必 <= 撤回临界区序号；
        # 撤回后签出的单（单号 > marker）绝不可能带 W。
        for no, order in store.offline.orders.items():
            carries_w = any(i.edition_key == "c1#v1"
                            for i in order.installs)
            if carries_w:
                self.assertLessEqual(no, marker,
                                     f"撤回后签发的单 {no} 携带错版")
            if no > marker:
                self.assertFalse(carries_w,
                                 f"撤回后单 {no} 仍携带错版正文")

        # 报告与订单日志一致：每个受影响终端的暴露单都真实携带 W
        report = store.withdrawal_report(wd["withdrawal_id"])
        self.assertEqual(report["summary"]["affected_terminals"],
                         len(report["terminals"]))
        for row in report["terminals"]:
            for no in row["exposure_order_nos"]:
                order = store.offline.orders[no]
                self.assertTrue(any(i.edition_key == "c1#v1"
                                    for i in order.installs))
            self.assertIn(row["status"],
                          ("pending_clear", "cleared"))

        # 并发阶段结束后，所有受影响终端重连领正确指令并回执 -> 全部结案
        for row in report["terminals"]:
            tid = row["terminal_id"]
            fix = store.pull_order(terminal_id=tid,
                                   request_id=f"fix-{tid}-{uuid.uuid4().hex}")
            store.submit_receipt(terminal_id=tid, order_no=fix["order_no"])
        final = store.withdrawal_report(wd["withdrawal_id"])
        self.assertEqual(final["summary"]["pending_clear"], 0)
        self.assertEqual(final["summary"]["cleared"],
                         final["summary"]["affected_terminals"])

    def test_concurrent_receipts_and_pulls_never_corrupt_progress(self):
        store, _, _, line = make_line_store()
        publish_v1(store)
        store.register_terminal("t", line)
        orders = [store.pull_order("t", f"r{i}")["order_no"]
                  for i in range(20)]

        def receipt(no: int) -> bool:
            res = store.submit_receipt("t", no)
            return res["accepted"]

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(receipt, orders))
        self.assertTrue(all(results))
        detail = store.get_terminal("t")
        self.assertEqual(detail["confirmed_order_no"], max(orders))
        self.assertEqual(len(detail["receipts"]), 20)
        # 重复并发回执同样安全
        with ThreadPoolExecutor(max_workers=8) as pool:
            dup = list(pool.map(
                lambda _: store.submit_receipt("t", orders[0])[
                    "duplicate"], range(20)))
        self.assertTrue(all(dup))
        self.assertEqual(store.get_terminal("t")["confirmed_order_no"],
                         max(orders))


class OfflinePersistenceTest(unittest.TestCase):
    def test_offline_state_round_trips_through_json_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.json")
            store = Store()
            store.set_persist_path(path)
            store.create_chapter("c1", "第1章", "line-a", "WRONG-v1")
            rev1 = store.enable_collaboration("c1")["current_revision_id"]
            store.submit_edit("c1", base_revision=rev1,
                              ops=[{"start": 0, "end": 5, "text": "RIGHT"}])
            pub = store.publish_manifest(
                product_line="line-a",
                entries=[{"chapter_id": "c1", "version": 1}])
            store.register_terminal("t1", "line-a")
            o1 = store.pull_order("t1", "req-persist")
            store.submit_receipt("t1", o1["order_no"])
            wd = store.withdraw_edition(chapter_id="c1", version=1)
            wd_id = wd["withdrawal_id"]
            marker_seq = store.offline.order_seq
            self.assertTrue(os.path.exists(path))

            # 模拟服务重启：全新 Store 从同一文件载入
            restarted = Store()
            restarted.set_persist_path(path)
            self.assertTrue(restarted.load())
            self.assertEqual(restarted.offline.order_seq, marker_seq)
            # 回执进度已接续
            self.assertEqual(
                restarted.get_terminal("t1")["confirmed_order_no"],
                o1["order_no"])
            # 旧请求号的指纹对应变更前状态 -> 重启后重放仍判定过期
            with self.assertRaises(ManualError) as expired_ctx:
                restarted.pull_order("t1", "req-persist")
            self.assertEqual(expired_ctx.exception.code,
                             "request_expired")
            # 单号序列接续：重启后新请求拿到更大的单号
            o_new = restarted.pull_order("t1", "req-after-restart")
            self.assertGreater(o_new["order_no"], marker_seq)
            # 新请求号在清单/确认未变时重放 -> 仍返回重启后签发的原单
            replay = restarted.pull_order("t1", "req-after-restart")
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["order_no"], o_new["order_no"])
            self.assertEqual(replay["installs"], o_new["installs"])
            # 撤回状态与报告接续
            report = restarted.withdrawal_report(wd_id)
            self.assertEqual(report["withdrawal_id"], wd_id)
            self.assertEqual(report["summary"]["affected_terminals"], 1)
            # 撤回黑名单仍然生效
            with self.assertRaises(ConflictError):
                restarted.publish_manifest(
                    product_line="line-a",
                    entries=[{"chapter_id": "c1", "version": 1}])
            # 旧单回执在重启后仍可处理（重复回执幂等、进度不退化）
            dup = restarted.submit_receipt("t1", o1["order_no"])
            self.assertTrue(dup["duplicate"])
            self.assertEqual(dup["confirmed_order_no"], o1["order_no"])
            # 发布的清单正文快照不依赖编辑流，重启后依旧
            current = restarted.current_manifest("line-a")
            self.assertEqual(current["entries"], [])  # v1 已撤回
            self.assertEqual(pub["entries"][0]["content"], "WRONG-v1")


if __name__ == "__main__":
    unittest.main()

"""检修工单与设备占用周期的领域层测试。"""

import unittest

from manual_service.store import (
    ConflictError,
    ManualError,
    NotFoundError,
    Store,
)


class _StoreCase(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.store.create_chapter("c-manual", "检修手册第3章", "line-field",
                                  "初始原文")
        self.rev1 = self.store.enable_collaboration(
            "c-manual")["current_revision_id"]

    def make_order(self, **kwargs):
        body = dict(
            chapter_id="c-manual",
            revision_id=self.rev1,
            steps=[
                {"step_id": "s1", "title": "断电挂牌", "equipment": ["eq-1"]},
                {"step_id": "s2", "title": "接地检查",
                 "depends_on": ["s1"], "equipment": ["eq-1", "eq-2"]},
            ],
            conditions={"eq-1": "lockout", "eq-2": "grounded"},
        )
        body.update(kwargs)
        return self.store.works.create_work_order(**body)


class WorkOrderTest(_StoreCase):
    # ----- 开单约束 -------------------------------------------------------

    def test_chapter_and_existing_revision_are_required(self):
        with self.assertRaises(NotFoundError):
            self.store.works.create_work_order(
                chapter_id="ghost", revision_id=self.rev1,
                steps=[{"step_id": "s1", "equipment": ["eq-1"]}],
                conditions={"eq-1": "lockout"})
        with self.assertRaises(NotFoundError) as ctx:
            self.store.works.create_work_order(
                chapter_id="c-manual", revision_id="rev_missing",
                steps=[{"step_id": "s1", "equipment": ["eq-1"]}],
                conditions={"eq-1": "lockout"})
        self.assertEqual(ctx.exception.code, "source_revision_not_found")
        with self.assertRaises(ManualError):
            self.store.works.create_work_order(
                chapter_id="c-manual",
                steps=[{"step_id": "s1", "equipment": ["eq-1"]}],
                conditions={"eq-1": "lockout"})

    def test_at_least_one_step_required(self):
        with self.assertRaises(ManualError) as ctx:
            self.store.works.create_work_order(
                chapter_id="c-manual", revision_id=self.rev1, steps=[])
        self.assertEqual(ctx.exception.code, "missing_field")

    def test_step_ids_are_unique(self):
        with self.assertRaises(ConflictError) as ctx:
            self.make_order(steps=[
                {"step_id": "s1", "equipment": ["eq-1"]},
                {"step_id": "s1", "equipment": ["eq-1"]},
            ])
        self.assertEqual(ctx.exception.code, "duplicate_step")

    def test_prerequisites_must_exist(self):
        with self.assertRaises(ManualError) as ctx:
            self.make_order(steps=[
                {"step_id": "s1", "depends_on": ["s9"],
                 "equipment": ["eq-1"]}])
        self.assertEqual(ctx.exception.code, "unknown_prerequisite")

    def test_dependency_cycle_rejected(self):
        with self.assertRaises(ConflictError) as ctx:
            self.make_order(steps=[
                {"step_id": "a", "depends_on": ["c"], "equipment": ["eq-1"]},
                {"step_id": "b", "depends_on": ["a"], "equipment": ["eq-1"]},
                {"step_id": "c", "depends_on": ["b"], "equipment": ["eq-1"]},
            ])
        self.assertEqual(ctx.exception.code, "dependency_cycle")
        self.assertEqual(set(ctx.exception.details["cycle"][:-1]),
                         {"a", "b", "c"})
        self.assertEqual(self.store.works.list_work_orders()["count"], 0)

    def test_one_condition_per_equipment(self):
        with self.assertRaises(ConflictError) as ctx:
            self.make_order(steps=[
                {"step_id": "s1", "equipment": [{"equipment_id": "eq-1",
                                                 "condition": "lockout"}]},
                {"step_id": "s2", "depends_on": ["s1"],
                 "equipment": [{"equipment_id": "eq-1",
                                "condition": "grounded"}]},
            ])
        self.assertEqual(ctx.exception.code, "mixed_equipment_condition")

    def test_missing_condition_for_used_equipment_rejected(self):
        with self.assertRaises(ManualError) as ctx:
            self.make_order(conditions={"eq-1": "lockout"})
        self.assertEqual(ctx.exception.code, "missing_equipment_condition")

    def test_order_snapshots_revision_content_and_progress(self):
        order = self.make_order()
        self.assertEqual(order["content"], "初始原文")
        self.assertEqual(order["source_version"], 1)
        # 后续校订不改变工单依据
        self.store.submit_edit(
            "c-manual", self.rev1,
            [{"start": 0, "end": len("初始原文"), "text": "全新正文"}])
        again = self.store.works.get_work_order(order["work_order_id"])
        self.assertEqual(again["content"], "初始原文")
        self.assertEqual(again["revision_id"], self.rev1)
        self.assertEqual(again["progress"],
                         {"total": 2, "signed": 0, "remaining": 2,
                          "signed_step_ids": []})
        self.assertEqual(again["status"], "open")

    # ----- 开单占用与原子性 ------------------------------------------------

    def test_order_acquires_cycles_for_all_equipment(self):
        order = self.make_order()
        eq1 = self.store.works.get_equipment("eq-1")
        eq2 = self.store.works.get_equipment("eq-2")
        self.assertEqual(eq1["condition"], "lockout")
        self.assertEqual(eq2["condition"], "grounded")
        self.assertEqual(eq1["stage"], "awaiting_ready")
        self.assertEqual(eq1["held_by_work_orders"],
                         [order["work_order_id"]])
        self.assertEqual(eq2["held_by_work_orders"],
                         [order["work_order_id"]])
        self.assertNotEqual(eq1["active_cycle_id"], eq2["active_cycle_id"])

    def test_second_order_with_same_condition_shares_cycle(self):
        first = self.make_order()
        cycle = self.store.works.get_equipment("eq-1")["active_cycle_id"]
        second = self.make_order()
        eq1 = self.store.works.get_equipment("eq-1")
        self.assertEqual(eq1["active_cycle_id"], cycle)
        self.assertEqual(sorted(eq1["held_by_work_orders"]),
                         sorted([first["work_order_id"],
                                 second["work_order_id"]]))
        self.assertEqual(len(eq1["cycle_history"]), 1)

    def test_order_with_other_condition_must_wait_for_handback(self):
        first = self.make_order()
        with self.assertRaises(ConflictError) as ctx:
            self.make_order(conditions={"eq-1": "isolated",
                                        "eq-2": "grounded"})
        self.assertEqual(ctx.exception.code, "equipment_condition_conflict")
        # 失败的开单没有留下任何占用
        eq1 = self.store.works.get_equipment("eq-1")
        self.assertEqual(eq1["held_by_work_orders"],
                         [first["work_order_id"]])
        with self.assertRaises(NotFoundError):
            self.store.works.get_equipment("eq-3")

    def test_failed_order_leaves_no_partial_occupation(self):
        first = self.make_order()
        # eq-9 不在任何周期里，会先开启；eq-1 条件冲突 -> 整单拒绝
        with self.assertRaises(ConflictError):
            self.store.works.create_work_order(
                chapter_id="c-manual", revision_id=self.rev1,
                steps=[{"step_id": "x", "equipment": ["eq-9", "eq-1"]}],
                conditions={"eq-9": "new", "eq-1": "isolated"})
        # eq-9 没有留下周期
        with self.assertRaises(NotFoundError):
            self.store.works.get_equipment("eq-9")
        self.assertEqual(
            self.store.works.get_equipment("eq-1")["held_by_work_orders"],
            [first["work_order_id"]])

    def test_equipment_handing_back_rejects_new_orders(self):
        self.make_order()
        # 结清占用：签核全部步骤
        self.store.works.mark_cycle_ready("eq-1", confirmed_by="duty")
        self.store.works.mark_cycle_ready("eq-2", confirmed_by="duty")
        self.store.works.get_equipment("eq-1")
        order = self.store.works.list_work_orders()["work_orders"][0]
        self.store.works.sign_step(order["id"], "s1", signer="a")
        self.store.works.sign_step(order["id"], "s2", signer="b")
        self.store.works.start_handback("eq-1", started_by="duty")
        with self.assertRaises(ConflictError) as ctx:
            self.make_order(steps=[{"step_id": "s1", "equipment": ["eq-1"]}],
                            conditions={"eq-1": "lockout"})
        self.assertEqual(ctx.exception.code, "equipment_handing_back")

    # ----- 签核 -----------------------------------------------------------

    def test_sign_requires_prerequisites(self):
        order = self.make_order()
        self.store.works.mark_cycle_ready("eq-1")
        self.store.works.mark_cycle_ready("eq-2")
        with self.assertRaises(ConflictError) as ctx:
            self.store.works.sign_step(order["work_order_id"], "s2")
        self.assertEqual(ctx.exception.code, "prerequisite_unsigned")

    def test_sign_requires_equipment_ready(self):
        order = self.make_order()
        self.store.works.mark_cycle_ready("eq-1")
        with self.assertRaises(ConflictError) as ctx:
            self.store.works.sign_step(order["work_order_id"], "s2")
        # 前置也没签 -> 先报前置
        self.assertEqual(ctx.exception.code, "prerequisite_unsigned")
        signed = self.store.works.sign_step(order["work_order_id"], "s1")
        self.assertTrue(signed["steps"][0]["signed"])
        with self.assertRaises(ConflictError) as ctx:
            self.store.works.sign_step(order["work_order_id"], "s2")
        self.assertEqual(ctx.exception.code, "equipment_not_ready")
        self.assertEqual(
            ctx.exception.details["equipment"][0]["equipment_id"], "eq-2")

    def test_sign_once_and_records_signer_and_actual_cycles(self):
        order = self.make_order()
        self.store.works.mark_cycle_ready("eq-1")
        self.store.works.mark_cycle_ready("eq-2")
        cycle1 = self.store.works.get_equipment("eq-1")["active_cycle_id"]
        cycle2 = self.store.works.get_equipment("eq-2")["active_cycle_id"]
        first = self.store.works.sign_step(
            order["work_order_id"], "s1", signer="alice")
        rec = first["signatures"][0]
        self.assertEqual(rec["signer"], "alice")
        self.assertEqual(rec["equipment_cycles"], {"eq-1": cycle1})
        with self.assertRaises(ConflictError) as ctx:
            self.store.works.sign_step(order["work_order_id"], "s1",
                                       signer="bob")
        self.assertEqual(ctx.exception.code, "step_already_signed")
        second = self.store.works.sign_step(
            order["work_order_id"], "s2", signer="bob")
        self.assertEqual(second["signatures"][1]["equipment_cycles"],
                         {"eq-1": cycle1, "eq-2": cycle2})
        self.assertEqual(second["status"], "closed")
        self.assertEqual(second["progress"]["signed"], 2)

    def test_hold_released_as_soon_as_no_unsigned_step_needs_it(self):
        order = self.make_order(steps=[
            {"step_id": "s1", "equipment": ["eq-1"]},
            {"step_id": "s2", "depends_on": ["s1"], "equipment": ["eq-2"]},
            {"step_id": "s3", "depends_on": ["s2"], "equipment": ["eq-2"]},
        ], conditions={"eq-1": "lockout", "eq-2": "grounded"})
        self.store.works.mark_cycle_ready("eq-1")
        self.store.works.mark_cycle_ready("eq-2")
        self.store.works.sign_step(order["work_order_id"], "s1")
        eq1 = self.store.works.get_equipment("eq-1")
        self.assertNotIn("eq-1", [e["equipment_id"]
                                  for e in self.store.works.get_work_order(
                                      order["work_order_id"])["equipment"]
                                  if e["held"]])
        self.assertEqual(eq1["held_by_work_orders"], [])
        # 因此可以立即开始交回 eq-1
        self.store.works.start_handback("eq-1", started_by="duty")
        # eq-2 仍被本单占用
        self.assertEqual(
            self.store.works.get_equipment("eq-2")["held_by_work_orders"],
            [order["work_order_id"]])

    def test_work_order_closes_when_all_steps_signed(self):
        order = self.make_order()
        self.store.works.mark_cycle_ready("eq-1")
        self.store.works.mark_cycle_ready("eq-2")
        self.store.works.sign_step(order["work_order_id"], "s1")
        result = self.store.works.sign_step(order["work_order_id"], "s2")
        self.assertEqual(result["status"], "closed")
        self.assertTrue(result["closed"])
        self.assertIsNotNone(result["closed_at"])
        self.assertEqual(
            self.store.works.get_equipment("eq-1")["held_by_work_orders"], [])
        self.assertEqual(
            self.store.works.get_equipment("eq-2")["held_by_work_orders"], [])
        with self.assertRaises(ConflictError):
            self.store.works.sign_step(order["work_order_id"], "s1")

    # ----- 停工 -----------------------------------------------------------

    def test_stop_releases_holds_keeps_signatures_and_blocks_signing(self):
        order = self.make_order()
        self.store.works.mark_cycle_ready("eq-1")
        self.store.works.sign_step(order["work_order_id"], "s1",
                                   signer="alice")
        stopped = self.store.works.stop_work_order(
            order["work_order_id"], reason="设备故障", stopped_by="lead")
        self.assertEqual(stopped["status"], "stopped")
        self.assertTrue(stopped["stopped"])
        self.assertEqual(stopped["stop_reason"], "设备故障")
        self.assertEqual([s["step_id"] for s in stopped["signatures"]],
                         ["s1"])
        self.assertEqual(
            self.store.works.get_equipment("eq-1")["held_by_work_orders"], [])
        self.assertEqual(
            self.store.works.get_equipment("eq-2")["held_by_work_orders"], [])
        with self.assertRaises(ConflictError) as ctx:
            self.store.works.sign_step(order["work_order_id"], "s2")
        self.assertEqual(ctx.exception.code, "work_order_stopped")
        # 重复停工幂等
        again = self.store.works.stop_work_order(order["work_order_id"])
        self.assertEqual(again["stopped_at"], stopped["stopped_at"])


class EquipmentCycleTest(_StoreCase):
    def test_ready_only_affects_exact_cycle_and_is_idempotent(self):
        order = self.make_order()
        cycle = self.store.works.get_equipment("eq-1")["active_cycle_id"]
        first = self.store.works.mark_cycle_ready("eq-1", cycle_id=cycle,
                                                  confirmed_by="duty")
        self.assertEqual(first["active_cycle"]["stage"], "ready")
        again = self.store.works.mark_cycle_ready("eq-1", cycle_id=cycle)
        self.assertEqual(again["active_cycle"]["stage"], "ready")
        self.assertEqual(again["active_cycle"]["ready_at"],
                         first["active_cycle"]["ready_at"])

    def test_cannot_start_handback_while_held(self):
        self.make_order()
        cycle = self.store.works.get_equipment("eq-1")["active_cycle_id"]
        with self.assertRaises(ConflictError) as ctx:
            self.store.works.start_handback("eq-1")
        self.assertEqual(ctx.exception.code, "equipment_in_use")
        self.assertEqual(
            self.store.works.get_equipment("eq-1")["active_cycle"]["stage"],
            "awaiting_ready")

    def test_awaiting_ready_cycle_can_complete_handback(self):
        order = self.make_order(steps=[
            {"step_id": "s1", "equipment": ["eq-1"]}],
            conditions={"eq-1": "lockout"})
        self.store.works.stop_work_order(order["work_order_id"])
        cycle = self.store.works.get_equipment("eq-1")["active_cycle_id"]
        self.store.works.start_handback("eq-1", cycle_id=cycle,
                                        started_by="duty")
        self.assertEqual(
            self.store.works.get_equipment("eq-1")["active_cycle"]["stage"],
            "handing_back")
        done = self.store.works.complete_handback("eq-1", cycle_id=cycle,
                                                  confirmed_by="duty")
        self.assertIsNone(done["active_cycle_id"])
        self.assertEqual(done["cycle_history"][0]["stage"], "completed")

    def test_complete_handback_requires_handback_started(self):
        order = self.make_order(steps=[
            {"step_id": "s1", "equipment": ["eq-1"]}],
            conditions={"eq-1": "lockout"})
        self.store.works.stop_work_order(order["work_order_id"])
        with self.assertRaises(ConflictError) as ctx:
            self.store.works.complete_handback("eq-1")
        self.assertEqual(ctx.exception.code, "invalid_cycle_transition")

    def test_stale_cycle_operation_does_not_touch_new_cycle(self):
        order = self.make_order(steps=[
            {"step_id": "s1", "equipment": ["eq-1"]}],
            conditions={"eq-1": "lockout"})
        self.store.works.stop_work_order(order["work_order_id"])
        old_cycle = self.store.works.get_equipment("eq-1")["active_cycle_id"]
        self.store.works.start_handback("eq-1", cycle_id=old_cycle)
        self.store.works.complete_handback("eq-1", cycle_id=old_cycle)
        # 新工单开启新周期
        new_order = self.make_order(steps=[
            {"step_id": "s1", "equipment": ["eq-1"]}],
            conditions={"eq-1": "lockout"})
        new_cycle = self.store.works.get_equipment("eq-1")["active_cycle_id"]
        self.assertNotEqual(old_cycle, new_cycle)
        # 旧周期的迟到就绪不改变新周期
        with self.assertRaises(ConflictError) as ctx:
            self.store.works.mark_cycle_ready("eq-1", cycle_id=old_cycle)
        self.assertEqual(ctx.exception.code, "stale_cycle")
        eq = self.store.works.get_equipment("eq-1")
        self.assertEqual(eq["active_cycle_id"], new_cycle)
        self.assertEqual(eq["active_cycle"]["stage"], "awaiting_ready")
        # 旧周期迟到的开始交回：拒绝，且不改动新周期
        with self.assertRaises(ConflictError) as ctx:
            self.store.works.start_handback("eq-1", cycle_id=old_cycle)
        self.assertEqual(ctx.exception.code, "stale_cycle")
        # 对已完成的旧周期重复确认交回完成：幂等空操作，不改动新周期
        repeated = self.store.works.complete_handback("eq-1",
                                                      cycle_id=old_cycle)
        self.assertEqual(repeated["active_cycle_id"], new_cycle)
        self.assertEqual(repeated["active_cycle"]["stage"],
                         "awaiting_ready")
        self.assertEqual(
            self.store.works.get_equipment("eq-1")["active_cycle"]["stage"],
            "awaiting_ready")
        self.assertEqual(
            self.store.works.get_equipment("eq-1")["held_by_work_orders"],
            [new_order["work_order_id"]])

    def test_repeated_complete_of_old_cycle_is_idempotent(self):
        order = self.make_order(steps=[
            {"step_id": "s1", "equipment": ["eq-1"]}],
            conditions={"eq-1": "lockout"})
        self.store.works.stop_work_order(order["work_order_id"])
        old_cycle = self.store.works.get_equipment("eq-1")["active_cycle_id"]
        self.store.works.start_handback("eq-1", cycle_id=old_cycle)
        self.store.works.complete_handback("eq-1", cycle_id=old_cycle)
        order2 = self.make_order(steps=[
            {"step_id": "s1", "equipment": ["eq-1"]}],
            conditions={"eq-1": "lockout"})
        new_cycle = self.store.works.get_equipment("eq-1")["active_cycle_id"]
        # 再对旧周期重复确认交回完成：幂等，且绝不推进新周期
        result = self.store.works.complete_handback("eq-1",
                                                    cycle_id=old_cycle)
        self.assertEqual(result["active_cycle_id"], new_cycle)
        self.assertEqual(result["active_cycle"]["stage"], "awaiting_ready")
        self.assertEqual(result["held_by_work_orders"],
                         [order2["work_order_id"]])

    def test_equipment_query_shows_cycle_and_holders(self):
        order = self.make_order()
        eq = self.store.works.get_equipment("eq-1")
        self.assertEqual(eq["active_cycle"]["condition"], "lockout")
        self.assertEqual(eq["active_cycle"]["stage"], "awaiting_ready")
        self.assertEqual(eq["held_by_work_orders"],
                         [order["work_order_id"]])

    def test_cycle_query_includes_equipment(self):
        order = self.make_order()
        cycle = self.store.works.get_equipment("eq-1")["active_cycle_id"]
        body = self.store.works.get_cycle(cycle)
        self.assertEqual(body["equipment_id"], "eq-1")
        self.assertEqual(body["holders"], [order["work_order_id"]])
        self.assertEqual(body["equipment"]["active_cycle_id"], cycle)


if __name__ == "__main__":
    unittest.main()

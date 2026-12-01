"""领域层单元测试：别名图、拆分歧义、整组原子切换、稿件生命周期、引用。"""

import unittest

from manual_service.store import (
    AmbiguousError,
    ConflictError,
    CycleError,
    GoneError,
    ManualError,
    NotFoundError,
    Store,
    find_cycle,
)


class CycleDetectionTest(unittest.TestCase):
    def test_no_cycle(self):
        self.assertIsNone(find_cycle({"a": "b", "b": "c"}))

    def test_self_loop(self):
        self.assertEqual(find_cycle({"a": "a"}), ["a", "a"])

    def test_two_node_cycle(self):
        cycle = find_cycle({"a": "b", "b": "a"})
        self.assertEqual(cycle, ["a", "b", "a"])

    def test_cycle_with_tail(self):
        cycle = find_cycle({"x": "a", "a": "b", "b": "a"})
        self.assertEqual(cycle, ["a", "b", "a"])

    def test_dangling_edge_is_not_cycle(self):
        self.assertIsNone(find_cycle({"a": "ghost"}))


class SplitAndLegacyTest(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.store.create_manuscript("old-31", "旧第31章", "旧正文31")
        self.store.create_chapter("new-a", "31章-A线", "line-a", "新正文A")
        self.store.create_chapter("new-b", "31章-B线", "line-b", "新正文B")

    def test_legacy_manuscript_resolves_before_delete(self):
        result = self.store.resolve_legacy("old-31")
        self.assertEqual(result["chapter"]["content"], "旧正文31")
        self.assertEqual(result["source"], "legacy_manuscript")

    def test_split_without_compat_target_returns_ambiguous_candidates(self):
        self.store.register_split("old-31", ["new-a", "new-b"])
        with self.assertRaises(AmbiguousError) as ctx:
            self.store.resolve_legacy("old-31")
        candidates = ctx.exception.details["candidates"]
        self.assertEqual([c["chapter_id"] for c in candidates],
                         ["new-a", "new-b"])
        self.assertEqual(ctx.exception.http_status, 300)

    def test_unknown_legacy_id_is_404(self):
        with self.assertRaises(NotFoundError):
            self.store.resolve_legacy("nope")

    def test_register_split_rejects_unknown_chapter(self):
        with self.assertRaises(NotFoundError):
            self.store.register_split("old-31", ["new-a", "ghost"])

    def test_confirmed_alias_dissolves_ambiguity_to_single_target(self):
        self.store.register_split("old-31", ["new-a", "new-b"])
        self.store.propose_alias("old-31", "new-b", "migration",
                                 note="B 线承接该编号")
        # 未认可前仍是歧义
        with self.assertRaises(AmbiguousError):
            self.store.resolve_legacy("old-31")
        self.store.approve_alias("old-31")
        result = self.store.resolve_legacy("old-31")
        self.assertEqual(result["chapter"]["id"], "new-b")
        self.assertEqual(result["alias_kind"], "migration")

    def test_alias_chain_mainline(self):
        self.store.create_chapter("main-9", "主线第9章", "mainline", "主线正文")
        self.store.propose_alias("old-9", "main-9", "mainline")
        self.store.approve_alias("old-9")
        result = self.store.resolve_legacy("old-9")
        self.assertEqual(result["alias_chain"], ["old-9"])
        self.assertEqual(result["chapter"]["id"], "main-9")

    def test_multi_hop_alias_chain(self):
        self.store.create_chapter("final", "最终章", "line-x", "终")
        self.store.apply_alias_group([
            {"alias_name": "h1", "target": "h2", "kind": "migration"},
            {"alias_name": "h2", "target": "final", "kind": "migration"},
        ])
        result = self.store.resolve_legacy("h1")
        self.assertEqual(result["alias_chain"], ["h1", "h2"])
        self.assertEqual(result["chapter"]["id"], "final")

    def test_deleted_manuscript_gone_for_public_but_listed_before_pin(self):
        self.store.delete_manuscript("old-31")
        with self.assertRaises(GoneError) as ctx:
            self.store.resolve_legacy("old-31")
        self.assertEqual(ctx.exception.details["reason"],
                         "manuscript_deleted")


class AliasGroupAtomicityTest(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.store.create_chapter("c1", "章1", "p1", "正文1")
        self.store.create_chapter("c2", "章2", "p2", "正文2")

    def test_group_applied_atomically_when_valid(self):
        record = self.store.apply_alias_group([
            {"alias_name": "g-a", "target": "c1", "kind": "mainline"},
            {"alias_name": "g-b", "target": "g-a", "kind": "migration"},
        ])
        self.assertTrue(record["group_id"].startswith("grp_"))
        names = {a["alias_name"] for a in self.store.list_aliases()}
        self.assertEqual(names, {"g-a", "g-b"})
        # 整组发布即认可
        self.assertTrue(all(a["approved"]
                            for a in self.store.list_aliases()))

    def test_group_with_cycle_is_rejected_entirely(self):
        before = list(self.store.aliases)
        with self.assertRaises(CycleError) as ctx:
            self.store.apply_alias_group([
                {"alias_name": "x", "target": "y", "kind": "migration"},
                {"alias_name": "y", "target": "x", "kind": "migration"},
            ])
        self.assertEqual(ctx.exception.details["cycle"],
                         ["x", "y", "x"])
        # 整组拒绝：线上状态保持不变
        self.assertEqual(list(self.store.aliases), before)

    def test_group_rejects_self_loop(self):
        with self.assertRaises(CycleError):
            self.store.apply_alias_group([
                {"alias_name": "solo", "target": "solo",
                 "kind": "migration"},
            ])

    def test_group_rejects_missing_target_without_partial_apply(self):
        with self.assertRaises(NotFoundError):
            self.store.apply_alias_group([
                {"alias_name": "ok", "target": "c1", "kind": "mainline"},
                {"alias_name": "bad", "target": "ghost",
                 "kind": "migration"},
            ])
        self.assertNotIn("ok", self.store.aliases)
        self.assertNotIn("bad", self.store.aliases)

    def test_group_cycle_against_existing_aliases_rejected(self):
        self.store.apply_alias_group([
            {"alias_name": "x", "target": "c1", "kind": "migration"},
        ])
        with self.assertRaises(CycleError):
            self.store.apply_alias_group([
                {"alias_name": "y", "target": "x", "kind": "migration"},
                # 把 x 改指回 y，与既有 y->x 成环
                {"alias_name": "x", "target": "y", "kind": "migration"},
            ])
        # 旧目标不变
        self.assertEqual(self.store.aliases["x"].target, "c1")

    def test_group_delete_entry(self):
        self.store.apply_alias_group([
            {"alias_name": "tmp", "target": "c1", "kind": "migration"},
        ])
        self.store.apply_alias_group([
            {"alias_name": "tmp", "target": None},
            {"alias_name": "keep", "target": "c2", "kind": "mainline"},
        ])
        self.assertNotIn("tmp", self.store.aliases)
        self.assertIn("keep", self.store.aliases)

    def test_group_rejects_alias_name_clashing_with_chapter_id(self):
        with self.assertRaises(ConflictError):
            self.store.apply_alias_group([
                {"alias_name": "c1", "target": "c2", "kind": "migration"},
            ])

    def test_empty_group_rejected(self):
        with self.assertRaises(ManualError):
            self.store.apply_alias_group([])

    def test_approve_alias_that_would_cycle_is_rejected(self):
        self.store.apply_alias_group([
            {"alias_name": "p", "target": "c1", "kind": "migration"},
        ])
        self.store.propose_alias("q", "p", "migration")
        # 把 p 改指 q（未认可），再认可 q 会成环
        self.store.propose_alias("p", "q", "migration")
        with self.assertRaises(CycleError):
            self.store.approve_alias("q")
        # 线上已认可的 p 仍是旧目标 c1
        self.assertEqual(self.store.aliases["p"].target, "c1")


class ReferenceTest(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.store.create_manuscript("old-7", "旧第7章", "旧正文v1")
        self.store.create_chapter("cur-7", "当前第7章", "line-a", "新正文")

    def test_pin_on_chapter_keeps_snapshot_after_content_change(self):
        ref = self.store.register_reference(mode="pinned",
                                            chapter_id="cur-7")
        ref_id = ref["id"]
        # 章节后来被改写
        self.store.chapters["cur-7"].content = "被改写后的正文"
        result = self.store.resolve_reference(ref_id)
        self.assertEqual(result["snapshot"]["content"], "新正文")
        self.assertEqual(result["mode"], "pinned")

    def test_pin_survives_manuscript_deletion_until_revocation(self):
        ref = self.store.register_reference(mode="pinned",
                                            legacy_id="old-7")
        ref_id = ref["id"]
        self.store.delete_manuscript("old-7")

        result = self.store.resolve_reference(ref_id)
        self.assertEqual(result["snapshot"]["content"], "旧正文v1")
        self.assertTrue(result["manuscript_deleted"])

        # 作者撤权：不返回内容，但能解释为何断开
        self.store.revoke_manuscript("old-7", reason="版权回收")
        with self.assertRaises(GoneError) as ctx:
            self.store.resolve_reference(ref_id)
        self.assertNotIn("content", ctx.exception.to_dict())
        self.assertEqual(ctx.exception.details["reason"],
                         "manuscript_revoked")
        self.assertIn("撤权", ctx.exception.details["explanation"])
        self.assertEqual(ctx.exception.details["revoke_reason"], "版权回收")

    def test_reference_level_revocation_explains_break(self):
        ref = self.store.register_reference(mode="pinned",
                                            chapter_id="cur-7")
        self.store.revoke_reference(ref["id"], reason="申请人离职")
        with self.assertRaises(GoneError) as ctx:
            self.store.resolve_reference(ref["id"])
        self.assertEqual(ctx.exception.details["reason"],
                         "reference_revoked")
        self.assertIn("reference_id", ctx.exception.details)

    def test_follow_reference_tracks_approved_alias(self):
        # 登记时旧稿仍在
        ref = self.store.register_reference(mode="follow",
                                            legacy_id="old-7")
        # 工作人员确认兼容别名：旧编号以后只指向迁移章
        self.store.propose_alias("old-7", "cur-7", "migration")
        self.store.approve_alias("old-7")
        result = self.store.resolve_reference(ref["id"])
        self.assertEqual(result["chapter"]["id"], "cur-7")
        self.assertEqual(result["alias_chain"], ["old-7"])

        # 旧稿随后删除也不影响 follow（它跟随别名而非旧稿）
        self.store.delete_manuscript("old-7")
        result = self.store.resolve_reference(ref["id"])
        self.assertEqual(result["chapter"]["id"], "cur-7")

    def test_follow_reference_breaks_when_alias_chain_broken(self):
        ref = self.store.register_reference(mode="follow",
                                            legacy_id="old-7")
        self.store.apply_alias_group([
            {"alias_name": "old-7", "target": "cur-7", "kind": "migration"},
        ])
        # 整组切换把别名改指向一个随后退休删除语义的断裂目标
        self.store.apply_alias_group([
            {"alias_name": "old-7", "target": None},
        ])
        self.store.delete_manuscript("old-7")
        with self.assertRaises(GoneError) as ctx:
            self.store.resolve_reference(ref["id"])
        self.assertEqual(ctx.exception.details["reason"],
                         "manuscript_deleted")

    def test_register_follow_on_ambiguous_legacy_rejected(self):
        self.store.create_chapter("cur-7b", "另一条线", "line-b", "正文B")
        self.store.register_split("old-7", ["cur-7", "cur-7b"])
        with self.assertRaises(AmbiguousError):
            self.store.register_reference(mode="follow",
                                          legacy_id="old-7")

    def test_register_requires_target(self):
        with self.assertRaises(ManualError):
            self.store.register_reference(mode="pinned")

    def test_invalid_mode_rejected(self):
        with self.assertRaises(ManualError):
            self.store.register_reference(mode="floating",
                                          chapter_id="cur-7")

    def test_pin_on_legacy_stores_origin_manuscript(self):
        ref = self.store.register_reference(mode="pinned",
                                            legacy_id="old-7")
        self.assertEqual(ref["origin_manuscript"], "old-7")
        self.assertIsNotNone(ref["snapshot"])


if __name__ == "__main__":
    unittest.main()

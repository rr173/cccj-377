"""协作校订的领域层测试：版本落位、冲突、译文生命周期、并发与持久化。"""

import os
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from manual_service.store import (
    ConflictError,
    ManualError,
    NotFoundError,
    Store,
    _map_segment,
    apply_ops,
    _normalise_ops,
)


def make_store(content: str = "abcdefghij") -> tuple[Store, str, str]:
    store = Store()
    store.create_chapter("ch", "章", "line", content)
    enabled = store.enable_collaboration("ch")
    return store, "ch", enabled["current_revision_id"]


class EnableAndReadRevisionTest(unittest.TestCase):
    def test_first_revision_is_snapshot_of_current_content(self):
        store = Store()
        store.create_chapter("ch", "章", "line", "当前正文")
        result = store.enable_collaboration("ch")
        self.assertFalse(result["already_enabled"])
        self.assertEqual(result["current_revision"]["content"], "当前正文")
        revision_id = result["current_revision_id"]

        revision = store.get_revision("ch", revision_id)
        self.assertEqual(revision["content"], "当前正文")
        self.assertTrue(revision["current"])
        self.assertEqual(revision["number"], 1)
        self.assertIsNone(revision["parent"])

    def test_enable_twice_is_idempotent(self):
        store, _, first = make_store("正文")
        again = store.enable_collaboration("ch")
        self.assertTrue(again["already_enabled"])
        self.assertEqual(again["current_revision_id"], first)

    def test_unknown_chapter_and_disabled_chapter(self):
        store = Store()
        with self.assertRaises(NotFoundError):
            store.enable_collaboration("ghost")
        store.create_chapter("ch", "章", "line", "正文")
        with self.assertRaises(ManualError) as ctx:
            store.get_collaboration("ch")
        self.assertEqual(ctx.exception.code, "collaboration_disabled")

    def test_unknown_revision_is_404(self):
        store, _, _ = make_store()
        with self.assertRaises(NotFoundError):
            store.get_revision("ch", "rev_nope")


class EditApplicationTest(unittest.TestCase):
    def test_replace_and_insert_build_new_version(self):
        store, _, base = make_store("abcdefghij")
        result = store.submit_edit("ch", base, [
            {"start": 0, "end": 1, "text": "A"},
            {"start": 5, "end": 7, "text": "XY"},
            {"start": 10, "end": 10, "text": "!"},
        ])
        self.assertTrue(result["accepted"])
        self.assertEqual(result["chapter_content"], "AbcdeXYhij!")
        self.assertEqual(result["base_revision_id"], base)
        self.assertEqual(store.get_chapter("ch").content, "AbcdeXYhij!")
        current = store.get_collaboration("ch")["current_revision_id"]
        self.assertEqual(current, result["revision_id"])
        self.assertEqual(store.get_revision("ch", current)["content"],
                         "AbcdeXYhij!")
        self.assertEqual(store.list_revisions("ch")["revisions"][-1]
                         ["number"], 2)

    def test_coordinates_are_unicode_code_points(self):
        store, _, base = make_store("甲😀乙")
        # 😀 在 Python 字符串里是一个码点；位置 2 指「乙」之前
        result = store.submit_edit("ch", base, [
            {"start": 2, "end": 3, "text": "丙"},
        ])
        self.assertEqual(result["chapter_content"], "甲😀丙")

    def test_empty_text_replaces_with_nothing(self):
        store, _, base = make_store("abc")
        result = store.submit_edit("ch", base, [
            {"start": 0, "end": 3, "text": ""}])
        self.assertEqual(result["chapter_content"], "")

    def test_out_of_range_rejected(self):
        store, _, base = make_store("abc")
        with self.assertRaises(ManualError) as ctx:
            store.submit_edit("ch", base, [
                {"start": 2, "end": 9, "text": "x"}])
        self.assertEqual(ctx.exception.code, "op_out_of_range")

    def test_negative_and_inverted_ranges_rejected(self):
        store, _, base = make_store("abc")
        for op in ({"start": -1, "end": 1, "text": "x"},
                   {"start": 2, "end": 1, "text": "x"}):
            with self.assertRaises(ManualError):
                store.submit_edit("ch", base, [op])

    def test_empty_batch_rejected(self):
        store, _, base = make_store("abc")
        with self.assertRaises(ManualError) as ctx:
            store.submit_edit("ch", base, [])
        self.assertEqual(ctx.exception.code, "empty_ops")

    def test_batch_is_atomic(self):
        store, _, base = make_store("abcdefghij")
        with self.assertRaises(ConflictError):
            store.submit_edit("ch", base, [
                {"start": 0, "end": 1, "text": "A"},
                {"start": 3, "end": 5, "text": "X"},
                {"start": 4, "end": 6, "text": "Y"},  # 与上一条相交
            ])
        self.assertEqual(store.get_chapter("ch").content, "abcdefghij")
        self.assertEqual(len(store.list_revisions("ch")["revisions"]), 1)


class WithinBatchConflictTest(unittest.TestCase):
    def setUp(self):
        self.store, _, self.base = make_store("abcdefghij")

    def _submit(self, ops):
        return self.store.submit_edit("ch", self.base, ops)

    def test_overlapping_replacements_conflict(self):
        with self.assertRaises(ConflictError) as ctx:
            self._submit([
                {"start": 1, "end": 4, "text": "X"},
                {"start": 3, "end": 6, "text": "Y"}])
        self.assertEqual(ctx.exception.details["conflict_reason"],
                         "overlapping_replacements")

    def test_touching_replacements_do_not_conflict(self):
        result = self._submit([
            {"start": 0, "end": 2, "text": "X"},
            {"start": 2, "end": 4, "text": "Y"}])
        self.assertEqual(result["chapter_content"], "XYefghij")

    def test_insertion_at_replacement_start_conflicts(self):
        with self.assertRaises(ConflictError):
            self._submit([
                {"start": 2, "end": 5, "text": "X"},
                {"start": 2, "end": 2, "text": "Y"}])

    def test_insertion_at_replacement_end_conflicts(self):
        with self.assertRaises(ConflictError):
            self._submit([
                {"start": 2, "end": 5, "text": "X"},
                {"start": 5, "end": 5, "text": "Y"}])

    def test_two_insertions_at_same_point_conflict(self):
        with self.assertRaises(ConflictError) as ctx:
            self._submit([
                {"start": 3, "end": 3, "text": "X"},
                {"start": 3, "end": 3, "text": "Y"}])
        self.assertEqual(ctx.exception.details["conflict_reason"],
                         "duplicate_insertion")

    def test_two_insertions_at_different_points_ok(self):
        result = self._submit([
            {"start": 3, "end": 3, "text": "X"},
            {"start": 1, "end": 1, "text": "Y"}])
        self.assertEqual(result["chapter_content"], "aYbcXdefghij")


class RebaseOldRevisionTest(unittest.TestCase):
    def setUp(self):
        self.store, _, self.base = make_store("0123456789")

    def test_old_base_edit_lands_at_offset_after_earlier_change(self):
        self.store.submit_edit("ch", self.base, [
            {"start": 0, "end": 1, "text": "AA"}])  # AA123456789
        result = self.store.submit_edit("ch", self.base, [
            {"start": 8, "end": 10, "text": "XY"}])
        # 旧稿 8..9 -> 新正文 9..10（前面多了 1 个码点）
        self.assertEqual(result["chapter_content"], "AA1234567XY")
        self.assertEqual(result["applied_ops"][0]["start"], 9)
        self.assertEqual(result["applied_ops"][0]["end"], 11)

    def test_old_base_insertion_before_earlier_change(self):
        self.store.submit_edit("ch", self.base, [
            {"start": 5, "end": 6, "text": "ZZ"}])
        result = self.store.submit_edit("ch", self.base, [
            {"start": 2, "end": 2, "text": "#"}])
        self.assertEqual(result["chapter_content"], "01#234ZZ6789")

    def test_old_base_edit_overlapping_later_change_rejected(self):
        self.store.submit_edit("ch", self.base, [
            {"start": 4, "end": 6, "text": "XX"}])
        with self.assertRaises(ConflictError) as ctx:
            self.store.submit_edit("ch", self.base, [
                {"start": 5, "end": 8, "text": "YY"}])
        self.assertEqual(ctx.exception.code, "edit_conflict")
        # 拒绝后正文不变
        self.assertEqual(self.store.get_chapter("ch").content,
                         "0123XX6789")

    def test_old_base_insertion_inside_later_replacement_rejected(self):
        self.store.submit_edit("ch", self.base, [
            {"start": 2, "end": 7, "text": "X"}])
        with self.assertRaises(ConflictError):
            self.store.submit_edit("ch", self.base, [
                {"start": 4, "end": 4, "text": "Y"}])

    def test_old_base_insertion_at_later_replacement_endpoint_rejected(self):
        self.store.submit_edit("ch", self.base, [
            {"start": 2, "end": 5, "text": "X"}])
        for point in (2, 5):
            with self.assertRaises(ConflictError):
                self.store.submit_edit("ch", self.base, [
                    {"start": point, "end": point, "text": "Y"}])

    def test_conflict_survives_content_being_edited_back(self):
        # V2: 改掉 1..3
        self.store.submit_edit("ch", self.base, [
            {"start": 1, "end": 3, "text": "XY"}])
        # V3: 又把同一段改回原样，正文与首版相同
        v2 = self.store.get_collaboration("ch")["current_revision_id"]
        restored = self.store.submit_edit("ch", v2, [
            {"start": 1, "end": 3, "text": "12"}])
        self.assertEqual(restored["chapter_content"], "0123456789")
        # 基于首版的改动仍然与 V2 的实际改动范围冲突
        with self.assertRaises(ConflictError):
            self.store.submit_edit("ch", self.base, [
                {"start": 1, "end": 2, "text": "Z"}])

    def test_edit_on_current_revision_may_rewrite_freely(self):
        v2 = self.store.submit_edit("ch", self.base, [
            {"start": 1, "end": 3, "text": "XY"}])["revision_id"]
        result = self.store.submit_edit("ch", v2, [
            {"start": 1, "end": 3, "text": "12"}])
        self.assertEqual(result["chapter_content"], "0123456789")

    def test_any_earlier_revision_can_be_a_base(self):
        # 版本总是串成一条线（新版本挂在当时的当前版本上），因此更早的
        # 任何一版都可以作为依据，冲突只由实际改动范围决定。
        v2 = self.store.submit_edit("ch", self.base, [
            {"start": 0, "end": 1, "text": "A"}])["revision_id"]
        v3 = self.store.submit_edit("ch", self.base, [
            {"start": 9, "end": 10, "text": "Z"}])["revision_id"]
        self.assertNotEqual(v2, v3)
        # v3 时正文为 A12345678Z；在其上替换 9..10 只与「当前版本自身」
        # 的改动范围重叠，允许重写
        result = self.store.submit_edit("ch", v3, [
            {"start": 9, "end": 10, "text": "Q"}])
        self.assertEqual(result["chapter_content"], "A12345678Q")
        # 基于首版的改动落位到当前原文：0..1 已由 v2 改过，冲突
        with self.assertRaises(ConflictError):
            self.store.submit_edit("ch", self.base, [
                {"start": 0, "end": 1, "text": "Q"}])
        # 未被改动过的区间可以正常落位
        result = self.store.submit_edit("ch", self.base, [
            {"start": 4, "end": 5, "text": "Q"}])
        self.assertEqual(result["chapter_content"], "A123Q5678Q")


class TranslationLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.store, self.chapter, self.base = make_store("hello world")

    def _translate(self, start=0, end=5, language="fr", text="bonjour",
                   revision=None):
        return self.store.submit_translation(
            self.chapter, language, text, start, end,
            revision_id=revision or self.base)

    def test_submit_sets_pending_and_source_text(self):
        translation = self._translate()
        self.assertEqual(translation["status"], "pending")
        self.assertEqual(translation["source_text"], "hello")
        self.assertEqual(translation["revision_id"], self.base)
        self.assertEqual(translation["start"], 0)
        self.assertEqual(translation["end"], 5)

    def test_non_empty_interval_required(self):
        with self.assertRaises(ManualError):
            self._translate(start=3, end=3)
        with self.assertRaises(ManualError):
            self._translate(start=4, end=2)
        with self.assertRaises(ManualError):
            self._translate(start=0, end=0)

    def test_interval_must_fit_revision(self):
        with self.assertRaises(ManualError) as ctx:
            self._translate(start=0, end=99)
        self.assertEqual(ctx.exception.code, "translation_out_of_range")

    def test_language_required(self):
        with self.assertRaises(ManualError):
            self._translate(language="")

    def test_approve_and_reject_are_recorded(self):
        first = self._translate(0, 5)
        approved = self.store.approve_translation(
            self.chapter, first["translation_id"], reviewer="ed")
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(approved["reviewed_by"], "ed")
        self.assertIsNotNone(approved["decided_at"])

        second = self._translate(6, 11, text="monde")
        rejected = self.store.reject_translation(
            self.chapter, second["translation_id"], reviewer="ed",
            reason="术语不一致")
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["note"], "术语不一致")

    def test_stale_translation_cannot_be_approved(self):
        translation = self._translate()
        self.store.submit_edit(self.chapter, self.base, [
            {"start": 2, "end": 4, "text": "XX"}])
        with self.assertRaises(ConflictError) as ctx:
            self.store.approve_translation(
                self.chapter, translation["translation_id"])
        self.assertEqual(ctx.exception.code, "translation_not_reviewable")

    def test_rejected_translation_cannot_be_approved(self):
        translation = self._translate()
        self.store.reject_translation(
            self.chapter, translation["translation_id"])
        with self.assertRaises(ConflictError):
            self.store.approve_translation(
                self.chapter, translation["translation_id"])

    def test_list_filters_by_language_and_status(self):
        a = self._translate(0, 5, language="fr")
        self._translate(6, 11, language="de", text="welt")
        self.store.approve_translation(self.chapter, a["translation_id"])

        french = self.store.list_translations(self.chapter, language="fr")
        self.assertEqual(len(french["translations"]), 1)
        approved = self.store.list_translations(
            self.chapter, status="approved")
        self.assertEqual([t["translation_id"] for t in
                          approved["translations"]],
                         [a["translation_id"]])
        pending = self.store.list_translations(
            self.chapter, status="pending")
        self.assertEqual(len(pending["translations"]), 1)


class TranslationInvalidationTest(unittest.TestCase):
    def setUp(self):
        self.store, self.chapter, self.base = make_store("abcdefghij")
        self.translation = self.store.submit_translation(
            self.chapter, "fr", "cde", 2, 5, revision_id=self.base)
        self.store.approve_translation(self.chapter,
                                       self.translation["translation_id"])

    def _current(self):
        return self.store.get_translation(
            self.chapter, self.translation["translation_id"])

    def test_replacement_before_segment_only_shifts_it(self):
        self.store.submit_edit(self.chapter, self.base, [
            {"start": 0, "end": 1, "text": "AA"}])
        current = self._current()
        self.assertEqual(current["status"], "approved")
        self.assertEqual((current["start"], current["end"]), (3, 6))
        self.assertEqual(current["source_text"], "cde")
        self.assertEqual(self.store.read_chapter(
            self.chapter, "fr")["content"][3:6], "cde")

    def test_insertion_at_segment_boundary_only_shifts(self):
        self.store.submit_edit(self.chapter, self.base, [
            {"start": 2, "end": 2, "text": "XX"}])
        current = self._current()
        self.assertEqual(current["status"], "approved")
        self.assertEqual((current["start"], current["end"]), (4, 7))
        self.assertEqual(current["source_text"], "cde")
        self.assertEqual(current["revision_id"],
                         self.store.get_collaboration(
                             self.chapter)["current_revision_id"])

    def test_insertion_after_segment_does_not_count_into_segment(self):
        self.store.submit_edit(self.chapter, self.base, [
            {"start": 8, "end": 8, "text": "ZZ"}])
        current = self._current()
        self.assertEqual((current["start"], current["end"]), (2, 5))
        self.assertEqual(current["source_text"], "cde")
        read = self.store.read_chapter(self.chapter, "fr")
        self.assertEqual(read["content"][current["start"]:current["end"]],
                         "cde")

    def test_insertion_inside_segment_makes_it_stale(self):
        self.store.submit_edit(self.chapter, self.base, [
            {"start": 3, "end": 3, "text": "X"}])
        current = self._current()
        self.assertEqual(current["status"], "stale")
        self.assertIn("stale_reason", current)
        self.assertEqual(
            self.store.read_chapter(self.chapter, "fr")["translations"], [])

    def test_intersecting_replacement_makes_it_stale(self):
        self.store.submit_edit(self.chapter, self.base, [
            {"start": 4, "end": 6, "text": "XX"}])
        self.assertEqual(self._current()["status"], "stale")

    def test_touching_replacement_keeps_it_valid(self):
        self.store.submit_edit(self.chapter, self.base, [
            {"start": 5, "end": 7, "text": "XX"}])
        current = self._current()
        self.assertEqual(current["status"], "approved")
        self.assertEqual((current["start"], current["end"]), (2, 5))
        self.assertEqual(current["source_text"], "cde")

    def test_staleness_is_not_undone_by_restoring_content(self):
        self.store.submit_edit(self.chapter, self.base, [
            {"start": 2, "end": 5, "text": "XYZ"}])
        self.assertEqual(self._current()["status"], "stale")
        current_rev = self.store.get_collaboration(
            self.chapter)["current_revision_id"]
        self.store.submit_edit(self.chapter, current_rev, [
            {"start": 2, "end": 5, "text": "cde"}])
        self.assertEqual(self._current()["status"], "stale")
        with self.assertRaises(ConflictError):
            self.store.approve_translation(
                self.chapter, self.translation["translation_id"])
        self.assertEqual(
            self.store.read_chapter(self.chapter, "fr")["content"],
            "abcdefghij")
        self.assertEqual(
            self.store.read_chapter(self.chapter, "fr")["translations"], [])

    def test_pending_translation_also_goes_stale(self):
        pending = self.store.submit_translation(
            self.chapter, "de", "efg", 4, 7, revision_id=self.base)
        self.store.submit_edit(self.chapter, self.base, [
            {"start": 5, "end": 6, "text": "X"}])
        self.assertEqual(
            self.store.get_translation(self.chapter,
                                       pending["translation_id"])["status"],
            "stale")


class TranslationPublicationTest(unittest.TestCase):
    def setUp(self):
        self.store, self.chapter, self.base = make_store("abcdefghij")

    def _pending(self, start, end, language="fr", text="t"):
        return self.store.submit_translation(
            self.chapter, language, text, start, end, revision_id=self.base)

    def test_overlapping_approved_segment_blocks_approval(self):
        first = self._pending(2, 6)
        second = self._pending(4, 8)
        self.store.approve_translation(self.chapter, first["translation_id"])
        with self.assertRaises(ConflictError) as ctx:
            self.store.approve_translation(
                self.chapter, second["translation_id"])
        self.assertEqual(ctx.exception.code, "overlapping_translation")

    def test_other_language_may_overlap(self):
        first = self._pending(2, 6, language="fr")
        second = self._pending(2, 6, language="de")
        self.store.approve_translation(self.chapter, first["translation_id"])
        approved = self.store.approve_translation(
            self.chapter, second["translation_id"])
        self.assertEqual(approved["status"], "approved")

    def test_explicit_supersede_with_identical_interval(self):
        first = self._pending(2, 6, text="old")
        self.store.approve_translation(self.chapter, first["translation_id"])
        second = self._pending(2, 6, text="new")
        result = self.store.approve_translation(
            self.chapter, second["translation_id"],
            supersedes=first["translation_id"])
        self.assertEqual(result["status"], "approved")
        old = self.store.get_translation(
            self.chapter, first["translation_id"])
        self.assertEqual(old["status"], "superseded")
        self.assertEqual(old["superseded_by"], second["translation_id"])
        # 读者只看到新的那一条
        read = self.store.read_chapter(self.chapter, "fr")
        self.assertEqual([seg["translation_id"] for seg in
                          read["translations"]], [second["translation_id"]])

    def test_supersede_requires_identical_interval(self):
        first = self._pending(2, 6)
        self.store.approve_translation(self.chapter, first["translation_id"])
        second = self._pending(1, 6)
        with self.assertRaises(ConflictError) as ctx:
            self.store.approve_translation(
                self.chapter, second["translation_id"],
                supersedes=first["translation_id"])
        self.assertEqual(ctx.exception.code, "invalid_supersede_target")

    def test_supersede_target_must_be_same_language_approved_segment(self):
        first = self._pending(2, 6, text="a")
        self.store.approve_translation(self.chapter, first["translation_id"])
        other = self._pending(0, 2, language="de", text="b")
        self.store.approve_translation(self.chapter, other["translation_id"])
        replacement = self._pending(2, 6, text="c")
        # 指向另一种语言、区间也不同的已审译段 -> 拒绝
        with self.assertRaises(ConflictError) as ctx:
            self.store.approve_translation(
                self.chapter, replacement["translation_id"],
                supersedes=other["translation_id"])
        self.assertEqual(ctx.exception.code, "invalid_supersede_target")
        # 指向非 approved 的译段同样拒绝
        rejected = self._pending(2, 6, text="d")
        self.store.reject_translation(self.chapter,
                                      rejected["translation_id"])
        with self.assertRaises(ConflictError):
            self.store.approve_translation(
                self.chapter, replacement["translation_id"],
                supersedes=rejected["translation_id"])
        # 原文不变时，合法的显式替代仍然可行
        result = self.store.approve_translation(
            self.chapter, replacement["translation_id"],
            supersedes=first["translation_id"])
        self.assertEqual(result["status"], "approved")

    def test_superseded_segment_is_not_returned(self):
        first = self._pending(2, 6)
        self.store.approve_translation(self.chapter, first["translation_id"])
        second = self._pending(2, 6)
        self.store.approve_translation(
            self.chapter, second["translation_id"],
            supersedes=first["translation_id"])
        read = self.store.read_chapter(self.chapter, "fr")
        self.assertEqual(len(read["translations"]), 1)


class ReaderViewTest(unittest.TestCase):
    def test_reader_returns_same_version_content_and_segments(self):
        store, chapter, base = make_store("0123456789")
        first = store.submit_translation(chapter, "fr", "A", 0, 3,
                                         revision_id=base)
        store.approve_translation(chapter, first["translation_id"])
        # 前面插入两个码点，版本与区间一并更新
        store.submit_edit(chapter, base, [
            {"start": 0, "end": 0, "text": "##"}])
        read = store.read_chapter(chapter, "fr")
        current = store.get_collaboration(chapter)
        self.assertEqual(read["revision_id"], current["current_revision_id"])
        self.assertEqual(read["content"], current["chapter_content"])
        segment = read["translations"][0]
        self.assertEqual(segment["revision_id"], read["revision_id"])
        self.assertEqual(read["content"][segment["start"]:segment["end"]],
                         segment["source_text"])

    def test_reader_without_language_returns_all_languages(self):
        store, chapter, base = make_store("abcdef")
        fr = store.submit_translation(chapter, "fr", "ab", 0, 2,
                                      revision_id=base)
        de = store.submit_translation(chapter, "de", "cd", 2, 4,
                                      revision_id=base)
        store.approve_translation(chapter, fr["translation_id"])
        store.approve_translation(chapter, de["translation_id"])
        read = store.read_chapter(chapter)
        self.assertEqual([seg["language"] for seg in read["translations"]],
                         ["de", "fr"])

    def test_unapproved_segments_not_visible_to_reader(self):
        store, chapter, base = make_store("abcdef")
        store.submit_translation(chapter, "fr", "ab", 0, 2, revision_id=base)
        read = store.read_chapter(chapter, "fr")
        self.assertEqual(read["translations"], [])


class ReferenceBindingTest(unittest.TestCase):
    """固定引用仍按原绑定的版本快照，不随校订移动。"""

    def test_pinned_reference_keeps_version_after_edits(self):
        store, chapter, base = make_store("abcdefghij")
        pinned = store.register_reference(mode="pinned", chapter_id=chapter)
        follow = store.register_reference(mode="follow", chapter_id=chapter)

        store.submit_edit(chapter, base, [
            {"start": 0, "end": 2, "text": "XY"}])

        pinned_view = store.resolve_reference(pinned["id"])
        self.assertEqual(pinned_view["snapshot"]["content"], "abcdefghij")
        follow_view = store.resolve_reference(follow["id"])
        self.assertEqual(follow_view["chapter"]["content"], "XYcdefghij")

    def test_pinned_legacy_reference_unaffected_by_edits(self):
        store = Store()
        store.create_manuscript("old-1", "旧章", "旧正文v1")
        store.create_chapter("ch", "章", "line", "新正文")
        ref = store.register_reference(mode="pinned", legacy_id="old-1")
        base = store.enable_collaboration("ch")["current_revision_id"]
        store.submit_edit("ch", base, [{"start": 0, "end": 1, "text": "Z"}])
        result = store.resolve_reference(ref["id"])
        self.assertEqual(result["snapshot"]["content"], "旧正文v1")


class PureFunctionTest(unittest.TestCase):
    def test_map_segment_boundaries(self):
        spans = [(2, 5, 3)]
        self.assertEqual(_map_segment(5, 8, spans), (5, 8))
        self.assertEqual(_map_segment(0, 2, spans), (0, 2))
        self.assertIsNone(_map_segment(1, 3, spans))

    def test_apply_ops_reports_actual_ranges(self):
        ops = _normalise_ops([
            {"start": 1, "end": 3, "text": "X"},
            {"start": 4, "end": 4, "text": "Y"}])
        content, applied = apply_ops("abcdef", ops)
        self.assertEqual(content, "aXdYef")
        self.assertEqual(applied, [(1, 3, 1), (4, 4, 1)])


class ConcurrencyTest(unittest.TestCase):
    def test_concurrent_disjoint_edits_from_same_base_all_land(self):
        store, chapter, base = make_store("0123456789")

        def edit(point):
            return store.submit_edit(chapter, base, [
                {"start": point, "end": point, "text": f"[{point}]"}])

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(edit, range(10)))

        content = store.get_chapter(chapter).content
        self.assertEqual(len(content), 10 + sum(len(f"[{p}]")
                                                 for p in range(10)))
        for point in range(10):
            self.assertIn(f"[{point}]", content)
        # 版本数 = 首版 + 10 次改动
        self.assertEqual(len(store.list_revisions(chapter)["revisions"]), 11)
        self.assertEqual(len(results), 10)

    def test_concurrent_conflicting_edits_only_one_wins(self):
        store, chapter, base = make_store("0123456789")

        def edit(marker):
            try:
                store.submit_edit(chapter, base, [
                    {"start": 2, "end": 6, "text": marker}])
                return "accepted"
            except ConflictError:
                return "rejected"

        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(edit, [f"<{i}>" for i in range(16)]))

        self.assertEqual(outcomes.count("accepted"), 1)
        self.assertEqual(outcomes.count("rejected"), 15)
        self.assertEqual(len(store.list_revisions(chapter)["revisions"]), 2)

    def test_readers_never_see_stale_segments_on_new_content(self):
        store, chapter, base = make_store("abcdefghij")
        translations = []
        for index, (start, end) in enumerate([(0, 2), (2, 4), (4, 6),
                                              (6, 8), (8, 10)]):
            translation = store.submit_translation(
                chapter, "fr", f"t{index}", start, end, revision_id=base)
            store.approve_translation(chapter, translation["translation_id"])
            translations.append(translation["translation_id"])

        failures = []
        stop = threading.Event()

        def reader():
            # 每次「读」都通过一次原子快照，正文、版本号与译段来自同一时刻
            while not stop.is_set():
                read = store.read_chapter(chapter, "fr")
                for segment in read["translations"]:
                    if segment["revision_id"] != read["revision_id"]:
                        failures.append("segment revision mismatch")
                    if read["content"][segment["start"]:segment["end"]] != \
                            segment["source_text"]:
                        failures.append("segment text mismatch")

        reader_threads = [threading.Thread(target=reader, daemon=True)
                          for _ in range(4)]
        for thread in reader_threads:
            thread.start()
        try:
            for point in range(0, 10):
                store.submit_edit(chapter, base, [
                    {"start": point, "end": point, "text": "x"}])
        finally:
            stop.set()
            for thread in reader_threads:
                thread.join(timeout=5)
        self.assertEqual(failures, [])

    def test_concurrent_review_and_edits(self):
        store, chapter, base = make_store("abcdefghij")
        pending = [store.submit_translation(
            chapter, "fr", f"t{i}", i, i + 1, revision_id=base)
            for i in range(10)]

        def review(translation):
            try:
                store.approve_translation(
                    chapter, translation["translation_id"])
                return "approved"
            except ConflictError:
                return "conflict"

        def edit(point):
            try:
                store.submit_edit(chapter, base, [
                    {"start": point, "end": point, "text": "#"}])
                return "edited"
            except ConflictError:
                return "conflict"

        with ThreadPoolExecutor(max_workers=10) as pool:
            futures = [pool.submit(review, t) for t in pending]
            futures += [pool.submit(edit, p) for p in range(10)]
            [future.result() for future in futures]

        read = store.read_chapter(chapter, "fr")
        for segment in read["translations"]:
            self.assertEqual(segment["revision_id"], read["revision_id"])
            self.assertEqual(
                read["content"][segment["start"]:segment["end"]],
                segment["source_text"])
            self.assertEqual(
                store.get_translation(chapter,
                                      segment["translation_id"])["status"],
                "approved")


class PersistenceTest(unittest.TestCase):
    def test_state_survives_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.json")
            store = Store()
            store.set_persist_path(path)
            store.create_chapter("ch", "章", "line", "abcdefghij")
            base = store.enable_collaboration("ch")["current_revision_id"]
            store.submit_edit("ch", base, [
                {"start": 0, "end": 2, "text": "XY"}])
            translation = store.submit_translation(
                "ch", "fr", "cd", 2, 4, revision_id=base)
            store.approve_translation("ch", translation["translation_id"])

            restored = Store()
            restored.set_persist_path(path)
            self.assertTrue(restored.load())

            collab = restored.get_collaboration("ch")
            self.assertEqual(collab["chapter_content"], "XYcdefghij")
            read = restored.read_chapter("ch", "fr")
            self.assertEqual(read["content"], "XYcdefghij")
            self.assertEqual(len(read["translations"]), 1)
            self.assertEqual(read["translations"][0]["start"], 2)
            self.assertEqual(read["translations"][0]["end"], 4)

            # 重启后可以按旧版本继续提交改动
            old = collab["revisions"][0]["revision_id"]
            result = restored.submit_edit("ch", old, [
                {"start": 8, "end": 9, "text": "Q"}])
            self.assertEqual(result["chapter_content"], "XYcdefghQj")
            # 译文随新版本平移
            self.assertEqual(restored.read_chapter(
                "ch", "fr")["translations"][0]["start"], 2)


if __name__ == "__main__":
    unittest.main()

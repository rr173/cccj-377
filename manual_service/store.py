"""领域核心：章节、兼容别名、稿件生命周期、外部引用与整组原子切换。

线程安全：全部读写都在 ``RLock`` 内完成。公开站一次切换一整组别名，
暂定图先完整校验（目标存在、无自环、全图无环），任一失败整组拒绝、
线上状态不变，因此外部引用不可能观察到中间态的重定向循环。
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

# ---------------------------------------------------------------------------
# 错误类型
# ---------------------------------------------------------------------------


class ManualError(Exception):
    """领域错误基类，携带稳定的机器可读 code 与 HTTP 状态码。"""

    http_status = 400
    code = "bad_request"

    def __init__(self, message: str, *, code: Optional[str] = None,
                 http_status: Optional[int] = None,
                 details: Optional[dict[str, Any]] = None):
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if http_status is not None:
            self.http_status = http_status
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {"error": self.code, "message": self.message, **self.details}


class NotFoundError(ManualError):
    http_status = 404
    code = "not_found"


class ConflictError(ManualError):
    http_status = 409
    code = "conflict"


class AmbiguousError(ManualError):
    """旧编号对应多个新章且没有已确认的兼容目标。"""

    http_status = 300
    code = "ambiguous"


class GoneError(ManualError):
    """引用已断开：撤权、删除或别名链断裂。不返回正文内容。"""

    http_status = 410
    code = "gone"


class CycleError(ManualError):
    http_status = 409
    code = "alias_cycle"


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


@dataclass
class Chapter:
    id: str
    title: str
    product_line: str
    content: str
    retired: bool = False
    created_at: str = field(default_factory=_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "product_line": self.product_line,
            "content": self.content,
            "retired": self.retired,
            "created_at": self.created_at,
        }


@dataclass
class Alias:
    """兼容别名：``alias_name`` 只指向 ``target`` 一个章节或下一级别名。

    kind 只允许：
      - ``mainline``：旧编号以后只指向主线章节；
      - ``migration``：旧编号以后只指向一个明确的迁移章节。
    """

    alias_name: str
    target: str
    kind: str  # mainline | migration
    approved: bool = False
    note: str = ""
    created_at: str = field(default_factory=_now)
    approved_at: Optional[str] = None
    group_id: Optional[str] = None
    # 重新提议时挂起的草案；认可前线上解析仍使用当前 target
    pending_proposal: Optional[dict[str, Any]] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "alias_name": self.alias_name,
            "target": self.target,
            "kind": self.kind,
            "approved": self.approved,
            "note": self.note,
            "created_at": self.created_at,
            "approved_at": self.approved_at,
            "group_id": self.group_id,
            "pending_proposal": self.pending_proposal,
        }


@dataclass
class Manuscript:
    """旧站持有的原始稿件。删除后普通解析不可读，但已固定引用的快照仍可读，
    直到作者撤权。"""

    legacy_id: str
    title: str
    content: str
    deleted: bool = False
    deleted_at: Optional[str] = None
    # 作者撤权：撤权后所有固定快照也不再返回正文
    revoked: bool = False
    revoked_at: Optional[str] = None
    revoke_reason: str = ""
    created_at: str = field(default_factory=_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "legacy_id": self.legacy_id,
            "title": self.title,
            "content": self.content,
            "deleted": self.deleted,
            "deleted_at": self.deleted_at,
            "revoked": self.revoked,
            "revoked_at": self.revoked_at,
            "revoke_reason": self.revoke_reason,
            "created_at": self.created_at,
        }


@dataclass
class Reference:
    """外部登记引用。

    mode:
      - ``pinned``：固定在登记那一刻的版本快照；
      - ``follow``：跟随管理员认可的兼容别名，否则跟随当前真实章节。
    """

    id: str
    mode: str  # pinned | follow
    chapter_id: Optional[str] = None
    legacy_id: Optional[str] = None
    # pinned 快照
    snapshot: Optional[dict[str, Any]] = None
    origin_manuscript: Optional[str] = None
    revoked: bool = False
    revoked_at: Optional[str] = None
    revoke_reason: str = ""
    created_at: str = field(default_factory=_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "mode": self.mode,
            "chapter_id": self.chapter_id,
            "legacy_id": self.legacy_id,
            "snapshot": self.snapshot,
            "origin_manuscript": self.origin_manuscript,
            "revoked": self.revoked,
            "revoked_at": self.revoked_at,
            "revoke_reason": self.revoke_reason,
            "created_at": self.created_at,
        }


@dataclass
class EditOp:
    """一次「把原文区间替换为指定文本」的改动。

    坐标以 Unicode 码点计（Python 字符串下标即码点），从零开始，左闭右开。
    ``start == end`` 表示插入，插在 ``start`` 这个码点位置之前。
    """

    start: int
    end: int
    text: str

    def to_dict(self) -> dict[str, Any]:
        return {"start": self.start, "end": self.end, "text": self.text}


@dataclass
class EditRevision:
    """章节的一个原文版本。

    ``ops`` 是相对 ``parent`` 的改动，``parent=None`` 表示该版本的正文由
    章节启用校订那一刻的正文（``base_content``）直接构成。

    ``applied`` 记录每批改动**获准时**在父版本中实际覆盖的区间
    ``[start, end)`` 与插入的新文本长度 ``new_len``；后续冲突判定一律以
    这些实际范围为准，事后把正文改回去也不会消除已经发生过的冲突。
    """

    id: str
    chapter_id: str
    number: int
    parent: Optional[str]
    ops: list[EditOp]
    content: str
    applied: list[dict[str, int]] = field(default_factory=list)
    created_at: str = field(default_factory=_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision_id": self.id,
            "chapter_id": self.chapter_id,
            "number": self.number,
            "parent": self.parent,
            "ops": [op.to_dict() for op in self.ops],
            "applied": [dict(span) for span in self.applied],
            "chars": len(self.content),
            "created_at": self.created_at,
        }


@dataclass
class Translation:
    """一段译文，绑定提交时的原文版本与区间。"""

    id: str
    chapter_id: str
    language: str
    revision_id: str
    start: int
    end: int
    source_text: str
    text: str
    status: str = "pending"  # pending | approved | rejected | superseded | stale
    translator: str = ""
    created_at: str = field(default_factory=_now)
    decided_at: Optional[str] = None
    reviewed_by: str = ""
    note: str = ""
    superseded_by: Optional[str] = None
    superseded_at: Optional[str] = None
    stale_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "translation_id": self.id,
            "chapter_id": self.chapter_id,
            "language": self.language,
            "revision_id": self.revision_id,
            "start": self.start,
            "end": self.end,
            "source_text": self.source_text,
            "text": self.text,
            "status": self.status,
            "translator": self.translator,
            "created_at": self.created_at,
            "decided_at": self.decided_at,
            "reviewed_by": self.reviewed_by,
            "note": self.note,
            "superseded_by": self.superseded_by,
            "superseded_at": self.superseded_at,
            "stale_reason": self.stale_reason,
        }


@dataclass
class Collaboration:
    """章节的校订开关状态与版本指针。"""

    chapter_id: str
    enabled_at: str
    base_content: str
    current_revision_id: Optional[str] = None
    enabled_by: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "chapter_id": self.chapter_id,
            "enabled": True,
            "enabled_at": self.enabled_at,
            "enabled_by": self.enabled_by,
            "base_content": self.base_content,
            "current_revision_id": self.current_revision_id,
        }


_VALID_ALIAS_KINDS = {"mainline", "migration"}
_VALID_REF_MODES = {"pinned", "follow"}

# 非终态：仍可被审核（通过 / 驳回 / 被替代 / 因源文改动过期）
# 仍在正文区间上生效、参与重叠约束的状态
_LIVE_TRANSLATION_STATES = {"pending", "approved"}

_STATUS_ALIASES = {
    "pending": "pending",
    "awaiting_review": "pending",
    "待审": "pending",
    "approved": "approved",
    "passed": "approved",
    "已通过": "approved",
    "rejected": "rejected",
    "驳回": "rejected",
    "superseded": "superseded",
    "被替代": "superseded",
    "stale": "stale",
    "expired": "stale",
    "过期": "stale",
}


# ---------------------------------------------------------------------------
# 纯函数：改动落位与冲突判定
# ---------------------------------------------------------------------------


def _normalise_ops(ops: list[Any]) -> list[EditOp]:
    normalised: list[EditOp] = []
    for raw in ops:
        if isinstance(raw, EditOp):
            op = raw
        elif isinstance(raw, dict):
            start = raw.get("start")
            end = raw.get("end")
            text = raw.get("text", "")
            if (isinstance(start, bool) or isinstance(end, bool)
                    or not isinstance(start, int) or not isinstance(end, int)):
                raise ManualError("每个改动都需要整数 start 与 end",
                                  code="invalid_op")
            if not isinstance(text, str):
                raise ManualError("改动的 text 必须是字符串",
                                  code="invalid_op")
            op = EditOp(start=start, end=end, text=text)
        else:
            raise ManualError("改动必须是 {start, end, text} 对象",
                              code="invalid_op")
        if op.start < 0 or op.end < op.start:
            raise ManualError(
                f"非法区间 [{op.start}, {op.end})：坐标不得为负且左端不大于右端",
                code="invalid_op")
        normalised.append(op)
    return normalised


def _sort_ops(ops: list[EditOp]) -> list[EditOp]:
    """稳定排序，记录同一位置的原始次序（同一位置只能有一次插入）。"""
    return sorted(ops, key=lambda op: (op.start, op.end))


def _check_within(ops: list[EditOp], limit: int,
                  reason: str = "out_of_range") -> None:
    for op in ops:
        if op.end > limit:
            raise ManualError(
                f"区间 [{op.start}, {op.end}) 超出正文长度 {limit}",
                code=reason)


def _conflicts_within(ops: list[EditOp]) -> None:
    """同一批改动必须互不冲突（由调用方保证 ops 已排序）。

    冲突定义：
      - 两个替换区间相交（区间半开，只有在端点相接时才不相交）；
      - 插入点落在另一改动的替换区间内（含端点）；
      - 两次插入落在同一点。
    插入与插入之间、插入与端点相接的替换之间不冲突。
    """
    for i in range(len(ops)):
        a = ops[i]
        for j in range(i + 1, len(ops)):
            b = ops[j]
            if a.end == a.start and b.end == b.start:
                if a.start == b.start:
                    raise ConflictError(
                        f"两次改动在同一位置 {a.start} 插入，互相冲突",
                        code="edit_conflict",
                        details={"conflict_reason": "duplicate_insertion",
                                 "point": a.start})
                continue
            if a.end > a.start and b.end > b.start:
                if max(a.start, b.start) < min(a.end, b.end):
                    raise ConflictError(
                        f"替换区间 [{a.start}, {a.end}) 与 "
                        f"[{b.start}, {b.end}) 相交",
                        code="edit_conflict",
                        details={"conflict_reason": "overlapping_replacements",
                                 "first": a.to_dict(), "second": b.to_dict()})
                continue
            insert, repl = (a, b) if a.end == a.start else (b, a)
            if repl.start <= insert.start <= repl.end:
                raise ConflictError(
                    f"插入点 {insert.start} 落在替换区间 "
                    f"[{repl.start}, {repl.end}) 内",
                    code="edit_conflict",
                    details={"conflict_reason": "insertion_inside_replacement",
                             "point": insert.start, "replacement": repl.to_dict()})


def apply_ops(text: str,
              ops: list[EditOp]) -> tuple[str, list[tuple[int, int, int]]]:
    """把 ``ops`` 应用到 ``text``。

    返回新正文与每个改动的 ``(start, end, new_len)``：``start/end`` 是该改动
    在原正文中**实际**覆盖的区间，``new_len`` 是替换文本的码点数。
    """
    ordered = _sort_ops(ops)
    _check_within(ordered, len(text))
    _conflicts_within(ordered)
    pieces: list[str] = []
    cursor = 0
    applied: list[tuple[int, int, int]] = []
    for op in ordered:
        pieces.append(text[cursor:op.start])
        pieces.append(op.text)
        applied.append((op.start, op.end, len(op.text)))
        cursor = op.end
    pieces.append(text[cursor:])
    return "".join(pieces), applied


def _map_insertion(point: int,
                   spans: list[tuple[int, int, int]]) -> tuple[int, bool]:
    """把旧正文里的插入点映射到新正文。

    插入点严格落在某次替换区间内部 -> 该插入已被覆盖（返回 False）；
    与替换区间端点重合 -> 保留并调整位置。
    ``spans`` 为 (start, end, new_len)，即改动在旧正文里的实际范围与新文本长度。
    """
    delta = 0
    for start, end, new_len in spans:
        if start < point < end:
            return 0, False
        if end <= point:
            delta += new_len - (end - start)
    return point + delta, True


def _map_segment(begin: int,
                 end: int,
                 spans: list[tuple[int, int, int]]) -> Optional[tuple[int, int]]:
    """把旧正文里的片段 [begin, end) 映射到新正文。

    替换区间与片段相交 -> 片段失效（返回 None）；落在片段内部的插入
    同样使片段失效；仅在片段外或边界上的插入只调整位置、不改变片段长度。
    """
    for start, stop, _ in spans:
        if start < stop:  # 替换：半开区间相交
            if max(begin, start) < min(end, stop):
                return None
        elif begin < start < end:  # 插入落在片段内部
            return None
    delta = 0
    for start, stop, new_len in spans:
        if stop <= begin:
            delta += new_len - (stop - start)
    return begin + delta, end + delta


# ---------------------------------------------------------------------------
# 纯函数：别名图环检测（迭代 DFS，避免长链递归）
# ---------------------------------------------------------------------------


def find_cycle(graph: dict[str, str]) -> Optional[list[str]]:
    """在 ``graph``（节点 -> 下一节点）中检测有向环，返回环上的节点序列。

    悬空目标（指向不存在的节点）不构成环，由调用方单独校验。
    """
    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[str, int] = {}
    for start in graph:
        if color.get(start, WHITE) != WHITE:
            continue
        color[start] = GRAY
        stack: list[tuple[str, int]] = [(start, 0)]
        while stack:
            node, idx = stack[-1]
            nxt = graph.get(node)
            if nxt is None:
                color[node] = BLACK
                stack.pop()
                continue
            if idx == 0:
                if color.get(nxt, WHITE) == GRAY:
                    # 从栈中第一次出现 nxt 的位置起构成环
                    path = [n for n, _ in stack]
                    return path[path.index(nxt):] + [nxt]
                if color.get(nxt, WHITE) == WHITE:
                    color[nxt] = GRAY
                    stack.append((nxt, 0))
                    continue
            # 后继已处理完或不存在于图中
            color[node] = BLACK
            stack.pop()
    return None


# ---------------------------------------------------------------------------
# 存储与领域服务
# ---------------------------------------------------------------------------


class Store:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.chapters: dict[str, Chapter] = {}
        self.aliases: dict[str, Alias] = {}
        # legacy_id -> 有序候选 chapter_id 列表（拆分结果）
        self.split_candidates: dict[str, list[str]] = {}
        self.manuscripts: dict[str, Manuscript] = {}
        self.references: dict[str, Reference] = {}
        self.groups: list[dict[str, Any]] = []
        # ----- 协作校订 -----
        self.collaborations: dict[str, Collaboration] = {}  # chapter_id ->
        # chapter_id -> revision_id -> 版本
        self.revisions: dict[str, dict[str, EditRevision]] = {}
        # chapter_id -> 按创建顺序排列的版本 id
        self.revision_order: dict[str, list[str]] = {}
        self.translations: dict[str, Translation] = {}
        # chapter_id -> language -> translation_id 集合
        self.translations_by_chapter: dict[str, dict[str, set[str]]] = {}
        self._persist_path: Optional[str] = None
        # ----- 离线清单 / 撤回 / 终端领单回执（见 offline.py）-----
        from .offline import OfflineService
        self.offline = OfflineService(self)
        # ----- 检修工单 / 设备占用周期（见 works.py）-----
        from .works import WorkOrderService
        self.works = WorkOrderService(self)

    # ----- 离线分发委托（领域层便捷入口；HTTP 层直接用 store.offline）-----

    def register_terminal(self, terminal_id: Any = None,
                          product_line: Any = None, name: str = "",
                          **kwargs: Any) -> dict[str, Any]:
        return self.offline.register_terminal(
            terminal_id=terminal_id, product_line=product_line,
            name=name, **kwargs)

    def publish_manifest(self, product_line: Any = None,
                         entries: Any = None, published_by: str = "",
                         note: str = "", **kwargs: Any) -> dict[str, Any]:
        return self.offline.publish_manifest(
            product_line=product_line, entries=entries,
            published_by=published_by, note=note, **kwargs)

    def publish_offline_manifest(self, *args: Any, **kwargs: Any
                                 ) -> dict[str, Any]:
        return self.offline.publish_manifest(*args, **kwargs)

    def list_manifests(self, product_line: Optional[str] = None,
                       **kwargs: Any) -> dict[str, Any]:
        return self.offline.list_manifests(product_line, **kwargs)

    def get_manifest(self, manifest_id: str) -> dict[str, Any]:
        return self.offline.get_manifest(manifest_id)

    def current_manifest(self, product_line: str) -> dict[str, Any]:
        return self.offline.current_manifest(product_line)

    def pull_order(self, terminal_id: Any = None, request_id: Any = None,
                   **kwargs: Any) -> dict[str, Any]:
        return self.offline.pull_order(
            terminal_id=terminal_id, request_id=request_id, **kwargs)

    def pull_terminal_order(self, *args: Any, **kwargs: Any
                             ) -> dict[str, Any]:
        return self.offline.pull_order(*args, **kwargs)

    def submit_receipt(self, terminal_id: Any = None, order_no: Any = None,
                       status: str = "installed",
                       installed: Optional[list[Any]] = None,
                       deleted: Optional[list[Any]] = None,
                       note: str = "", **kwargs: Any) -> dict[str, Any]:
        return self.offline.submit_receipt(
            terminal_id=terminal_id, order_no=order_no, status=status,
            installed=installed, deleted=deleted, note=note, **kwargs)

    def submit_install_receipt(self, *args: Any, **kwargs: Any
                               ) -> dict[str, Any]:
        return self.offline.submit_receipt(*args, **kwargs)

    def withdraw_edition(self, product_line: Any = None, chapter_id: Any = None,
                         version: Any = None, revision_id: Any = None,
                         edition_id: Any = None, reason: str = "",
                         withdrawn_by: str = "", **kwargs: Any
                         ) -> dict[str, Any]:
        return self.offline.withdraw_edition(
            product_line=product_line, chapter_id=chapter_id, version=version,
            revision_id=revision_id, edition_id=edition_id, reason=reason,
            withdrawn_by=withdrawn_by, **kwargs)

    def recall_edition(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return self.offline.withdraw_edition(*args, **kwargs)

    def withdrawal_report(self, withdrawal_id: str,
                          status_filter: Optional[str] = None,
                          **kwargs: Any) -> dict[str, Any]:
        return self.offline.withdrawal_report(
            withdrawal_id, status_filter=status_filter, **kwargs)

    def get_withdrawal_report(self, *args: Any, **kwargs: Any
                              ) -> dict[str, Any]:
        return self.offline.withdrawal_report(*args, **kwargs)

    def list_withdrawals(self) -> dict[str, Any]:
        return self.offline.list_withdrawals()

    def list_terminals(self, product_line: Optional[str] = None
                       ) -> dict[str, Any]:
        return self.offline.list_terminals(product_line)

    def get_terminal(self, terminal_id: str) -> dict[str, Any]:
        return self.offline.get_terminal(terminal_id)

    def get_edition_content(self, edition_id: str) -> dict[str, Any]:
        return self.offline.get_edition_content(edition_id)

    def get_edition_content_by_ref(self, product_line: str,
                                  chapter_id: str,
                                  version: Any) -> dict[str, Any]:
        return self.offline.get_edition_content_by_ref(
            product_line, chapter_id, version)

    # ----- 章节 -----------------------------------------------------------

    def create_chapter(self, chapter_id: str, title: str, product_line: str,
                       content: str) -> dict[str, Any]:
        with self._lock:
            if chapter_id in self.chapters:
                raise ConflictError(f"章节 {chapter_id} 已存在",
                                    code="chapter_exists")
            chapter = Chapter(id=chapter_id, title=title,
                              product_line=product_line, content=content)
            self.chapters[chapter_id] = chapter
            self._persist_locked()
            return chapter.to_dict()

    def get_chapter(self, chapter_id: str) -> Chapter:
        with self._lock:
            chapter = self.chapters.get(chapter_id)
            if chapter is None:
                raise NotFoundError(f"章节 {chapter_id} 不存在")
            return chapter

    def retire_chapter(self, chapter_id: str) -> dict[str, Any]:
        with self._lock:
            chapter = self.get_chapter(chapter_id)
            chapter.retired = True
            self._persist_locked()
            return chapter.to_dict()

    # ----- 旧稿件 ---------------------------------------------------------

    def create_manuscript(self, legacy_id: str, title: str,
                          content: str) -> dict[str, Any]:
        with self._lock:
            if legacy_id in self.manuscripts:
                raise ConflictError(f"旧编号 {legacy_id} 已有稿件",
                                    code="manuscript_exists")
            manuscript = Manuscript(legacy_id=legacy_id, title=title,
                                    content=content)
            self.manuscripts[legacy_id] = manuscript
            self._persist_locked()
            return manuscript.to_dict()

    def delete_manuscript(self, legacy_id: str) -> dict[str, Any]:
        """旧站删除自己持有的稿件。固定快照不受影响，直到作者撤权。"""
        with self._lock:
            manuscript = self._require_manuscript(legacy_id)
            if not manuscript.deleted:
                manuscript.deleted = True
                manuscript.deleted_at = _now()
                self._persist_locked()
            return manuscript.to_dict()

    def revoke_manuscript(self, legacy_id: str,
                          reason: str = "") -> dict[str, Any]:
        """作者撤权：撤权后所有基于该稿件的固定引用不再返回正文。"""
        with self._lock:
            manuscript = self._require_manuscript(legacy_id)
            manuscript.revoked = True
            manuscript.revoked_at = _now()
            manuscript.revoke_reason = reason or "作者撤权"
            self._persist_locked()
            return manuscript.to_dict()

    def _require_manuscript(self, legacy_id: str) -> Manuscript:
        manuscript = self.manuscripts.get(legacy_id)
        if manuscript is None:
            raise NotFoundError(f"旧编号 {legacy_id} 不存在")
        return manuscript

    # ----- 拆分 -----------------------------------------------------------

    def register_split(self, legacy_id: str,
                       candidate_chapter_ids: list[str]) -> dict[str, Any]:
        """登记同一旧章拆出的多个新章（可重复调用以覆盖候选集）。"""
        with self._lock:
            for cid in candidate_chapter_ids:
                if cid not in self.chapters:
                    raise NotFoundError(
                        f"候选章节 {cid} 不存在，无法登记拆分")
            # 去重但保序
            seen: set[str] = set()
            ordered: list[str] = []
            for cid in candidate_chapter_ids:
                if cid not in seen:
                    seen.add(cid)
                    ordered.append(cid)
            self.split_candidates[legacy_id] = ordered
            self._persist_locked()
            return {
                "legacy_id": legacy_id,
                "candidate_chapter_ids": ordered,
            }

    # ----- 别名 -----------------------------------------------------------

    def _validate_alias_targets_locked(
            self, tentative: dict[str, Alias],
            deletes: set[str]) -> None:
        """校验暂定别名集：kind 合法、无自环、目标必须是章节或有效别名。"""
        # 模拟删除后的线上别名
        effective = {
            name: alias for name, alias in self.aliases.items()
            if name not in deletes
        }
        effective.update(tentative)

        active_chapter_ids = set(self.chapters.keys())
        for name, alias in effective.items():
            if alias.kind not in _VALID_ALIAS_KINDS:
                raise ManualError(
                    f"别名 {name} 的 kind 必须是 mainline 或 migration",
                    code="invalid_alias_kind")
            if alias.target == name:
                raise CycleError(
                    f"别名 {name} 自指，形成重定向循环",
                    details={"cycle": [name, name]})
            target_is_chapter = alias.target in active_chapter_ids
            target_is_alias = alias.target in effective
            if not (target_is_chapter or target_is_alias):
                raise NotFoundError(
                    f"别名 {name} 的目标 {alias.target} "
                    "既不是存在的章节也不是有效别名",
                    code="alias_target_missing")
            # 别名不能与现行章节 ID 撞名，否则公开解析产生二义
            if name in active_chapter_ids:
                raise ConflictError(
                    f"别名 {name} 与现行章节 ID 冲突",
                    code="alias_name_conflict")

    def propose_alias(self, alias_name: str, target: str, kind: str,
                      note: str = "") -> dict[str, Any]:
        """工作人员登记待确认的兼容别名（尚未被管理员认可，公开解析不采用）。

        对已存在别名的重新提议只挂起为草案，不改变线上已认可目标；
        管理员认可后草案才生效。
        """
        with self._lock:
            if kind not in _VALID_ALIAS_KINDS:
                raise ManualError(
                    "kind 必须是 mainline 或 migration",
                    code="invalid_alias_kind")
            proposal = Alias(alias_name=alias_name, target=target,
                             kind=kind, note=note)
            self._validate_alias_targets_locked(
                {alias_name: proposal}, set())
            existing = self.aliases.get(alias_name)
            if existing is None:
                self.aliases[alias_name] = proposal
            else:
                existing.pending_proposal = {
                    "target": target, "kind": kind, "note": note,
                    "proposed_at": _now(),
                }
            self._persist_locked()
            return (existing.to_dict() if existing else proposal.to_dict())

    def approve_alias(self, alias_name: str) -> dict[str, Any]:
        """管理员认可兼容别名。认可前对认可后将生效的图做整图无环校验。"""
        with self._lock:
            alias = self.aliases.get(alias_name)
            if alias is None:
                raise NotFoundError(f"别名 {alias_name} 不存在")

            # 有待决草案则认可草案，否则认可当前记录
            if alias.pending_proposal is not None:
                pending = alias.pending_proposal
                candidate = Alias(
                    alias_name, pending["target"], pending["kind"],
                    approved=True, note=pending.get("note", ""))
            else:
                candidate = Alias(
                    alias_name, alias.target, alias.kind, approved=True,
                    note=alias.note)

            self._validate_alias_targets_locked(
                {alias_name: candidate}, set())
            # 模拟「当前认可 + 所有挂起草案将来都生效」的未来全图：
            # 若未来图有环，现在就拒绝，避免留下认可后必成环的隐患
            future_graph: dict[str, str] = {}
            for name, other in self.aliases.items():
                if other.pending_proposal is not None:
                    future_graph[name] = other.pending_proposal["target"]
                else:
                    future_graph[name] = other.target
            future_graph[alias_name] = candidate.target
            cycle = find_cycle(future_graph)
            if cycle:
                raise CycleError(
                    "认可该别名会形成重定向循环（含挂起草案的未来图），"
                    "已拒绝，线上状态不变",
                    details={"cycle": cycle})

            alias.target = candidate.target
            alias.kind = candidate.kind
            alias.note = candidate.note
            alias.approved = True
            alias.approved_at = _now()
            alias.pending_proposal = None
            self._persist_locked()
            return alias.to_dict()

    def apply_alias_group(self, entries: list[dict[str, Any]]) -> dict[str, Any]:
        """公开站一次切换一整组别名。

        全部条目先在暂定图上校验（目标存在、无自环、全图无环），任一失败
        整组拒绝、线上状态保持不变；全部通过后在锁内原子生效。
        已存在的别名更新后视为重新发布，需要重新认可（approved 重置）。
        ``target=None`` 表示删除该别名。
        """
        if not isinstance(entries, list) or not entries:
            raise ManualError("别名组不能为空", code="empty_group")

        with self._lock:
            group_id = _new_id("grp")
            tentative: dict[str, Alias] = {}
            deletes: set[str] = set()

            for entry in entries:
                name = entry.get("alias_name")
                if not name:
                    raise ManualError("每个条目都需要 alias_name",
                                      code="invalid_group_entry")
                target = entry.get("target")
                if target is None:
                    deletes.add(name)
                    continue
                kind = entry.get("kind", "migration")
                if kind not in _VALID_ALIAS_KINDS:
                    raise ManualError(
                        f"别名 {name} 的 kind 必须是 mainline 或 migration",
                        code="invalid_alias_kind")
                tentative[name] = Alias(
                    alias_name=name, target=target, kind=kind,
                    note=entry.get("note", ""), group_id=group_id)

            # 1) 目标存在性 / 自环 / 命名冲突校验（暂定图）
            self._validate_alias_targets_locked(tentative, deletes)

            # 2) 暂定全图无环校验
            effective = {
                n: a for n, a in self.aliases.items() if n not in deletes
            }
            effective.update(tentative)
            graph = {n: a.target for n, a in effective.items()}
            cycle = find_cycle(graph)
            if cycle:
                raise CycleError(
                    "整组切换会形成重定向循环，整组拒绝，线上状态不变",
                    details={"cycle": cycle, "group_id": group_id})

            # 3) 全部通过 -> 原子生效
            applied: list[dict[str, Any]] = []
            for name in deletes:
                if name in self.aliases:
                    del self.aliases[name]
            for name, alias in tentative.items():
                alias.approved = True  # 整组切换即管理员认可的发布动作
                alias.approved_at = _now()
                self.aliases[name] = alias
                applied.append(alias.to_dict())

            record = {
                "group_id": group_id,
                "applied_at": _now(),
                "deletes": sorted(deletes),
                "entries": applied,
            }
            self.groups.append(record)
            self._persist_locked()
            return record

    def list_aliases(self) -> list[dict[str, Any]]:
        with self._lock:
            return [a.to_dict() for a in self.aliases.values()]

    # ----- 公开解析 -------------------------------------------------------

    def _resolve_alias_chain_locked(
            self, name: str) -> tuple[Optional[Chapter], list[str],
                                      Optional[str]]:
        """沿 *已认可* 别名链解析到章节。

        返回 (章节或 None, 访问过的别名链, 断裂原因)。
        已认可别名在发布前做过无环校验，但这里仍做 visited 防御。
        """
        chain: list[str] = []
        visited: set[str] = set()
        current = name
        while True:
            if current in visited:
                raise CycleError(
                    "别名链出现循环",
                    details={"cycle": chain + [current]})
            visited.add(current)
            alias = self.aliases.get(current)
            if alias is None or not alias.approved:
                return None, chain, (
                    f"别名 {current} 不存在或尚未被管理员认可")
            chain.append(current)
            if alias.target in self.chapters:
                return self.chapters[alias.target], chain, None
            current = alias.target

    def resolve_legacy(self, legacy_id: str) -> dict[str, Any]:
        """公开站解析历史章节编号（外部书签入口）。"""
        with self._lock:
            # 1) 已认可的兼容别名优先：旧编号以后只指向唯一目标
            if legacy_id in self.aliases and self.aliases[legacy_id].approved:
                chapter, chain, broken = self._resolve_alias_chain_locked(
                    legacy_id)
                if broken is not None:
                    raise GoneError(
                        f"历史编号 {legacy_id} 的兼容别名链已断裂：{broken}",
                        details={"legacy_id": legacy_id, "alias_chain": chain,
                                 "reason": "alias_chain_broken"})
                assert chapter is not None
                return {
                    "status": "resolved",
                    "legacy_id": legacy_id,
                    "alias_chain": chain,
                    "alias_kind": self.aliases[chain[0]].kind,
                    "chapter": chapter.to_dict(),
                }

            # 2) 拆分产生多个新章且未选兼容目标 -> 歧义候选，绝不任意挑
            candidates = self.split_candidates.get(legacy_id)
            if candidates:
                payload = [{
                    "chapter_id": cid,
                    "title": self.chapters[cid].title,
                    "product_line": self.chapters[cid].product_line,
                } for cid in candidates if cid in self.chapters]
                raise AmbiguousError(
                    f"历史编号 {legacy_id} 已拆分为多个章节，"
                    "且没有已确认的兼容目标，请显式选择",
                    details={"legacy_id": legacy_id,
                             "candidates": payload})

            # 3) 旧站原稿：删除后普通公开解析不再返回内容
            manuscript = self.manuscripts.get(legacy_id)
            if manuscript is not None:
                if manuscript.deleted:
                    raise GoneError(
                        f"历史编号 {legacy_id} 的旧站稿件已删除",
                        details={"legacy_id": legacy_id,
                                 "reason": "manuscript_deleted",
                                 "deleted_at": manuscript.deleted_at})
                return {
                    "status": "resolved",
                    "legacy_id": legacy_id,
                    "source": "legacy_manuscript",
                    "chapter": {
                        "id": legacy_id,
                        "title": manuscript.title,
                        "content": manuscript.content,
                        "product_line": "legacy",
                        "retired": False,
                    },
                }

            raise NotFoundError(
                f"历史编号 {legacy_id} 无法解析：没有兼容别名、拆分候选或原稿",
                code="unresolvable_legacy_id")

    # ----- 外部引用 -------------------------------------------------------

    def register_reference(self, *, mode: str,
                           chapter_id: Optional[str] = None,
                           legacy_id: Optional[str] = None
                           ) -> dict[str, Any]:
        """登记外部新引用。

        - pinned：登记到当前真实章节并固定那一版（快照）；
        - follow：跟随管理员认可的兼容别名，否则跟随当前章节。
        """
        if mode not in _VALID_REF_MODES:
            raise ManualError("mode 必须是 pinned 或 follow",
                              code="invalid_reference_mode")
        with self._lock:
            ref_id = _new_id("ref")
            ref = Reference(id=ref_id, mode=mode, chapter_id=chapter_id,
                            legacy_id=legacy_id)

            if chapter_id is not None:
                chapter = self.chapters.get(chapter_id)
                if chapter is None:
                    raise NotFoundError(f"章节 {chapter_id} 不存在")
                if mode == "pinned":
                    ref.snapshot = self._snapshot_from_chapter(chapter)
            elif legacy_id is not None:
                # 登记时必须能解析到一个真实章节（歧义/未知一律拒绝登记）
                resolved = self._resolve_for_reference_locked(legacy_id)
                resolved_chapter = resolved["chapter"]
                ref.chapter_id = resolved_chapter["id"]
                if mode == "pinned":
                    ref.snapshot = self._snapshot_from_dict(
                        resolved_chapter)
                    ref.origin_manuscript = legacy_id
            else:
                raise ManualError(
                    "必须提供 chapter_id 或 legacy_id 之一",
                    code="missing_reference_target")

            self.references[ref_id] = ref
            self._persist_locked()
            return ref.to_dict()

    def _snapshot_from_chapter(self, chapter: Chapter) -> dict[str, Any]:
        return self._snapshot_from_dict(chapter.to_dict())

    def _snapshot_from_dict(self, chapter: dict[str, Any]) -> dict[str, Any]:
        return {
            "chapter_id": chapter["id"],
            "title": chapter["title"],
            "product_line": chapter["product_line"],
            "content": chapter["content"],
            "pinned_at": _now(),
            "version": uuid.uuid4().hex[:8],
        }

    def _resolve_for_reference_locked(self, legacy_id: str) -> dict[str, Any]:
        """供 follow 引用使用：复用公开解析，但把异常转成结构化结果。"""
        try:
            return self.resolve_legacy(legacy_id)
        except AmbiguousError as exc:
            raise AmbiguousError(
                "引用登记失败：该历史编号存在歧义候选，"
                "请先确认兼容别名或直接指定 chapter_id",
                details=exc.details)
        except GoneError:
            raise

    def resolve_reference(self, ref_id: str) -> dict[str, Any]:
        with self._lock:
            ref = self.references.get(ref_id)
            if ref is None:
                raise NotFoundError(f"引用 {ref_id} 不存在")

            if ref.mode == "pinned":
                return self._resolve_pinned_locked(ref)
            return self._resolve_follow_locked(ref)

    def _resolve_pinned_locked(self, ref: Reference) -> dict[str, Any]:
        # 1) 引用级撤权优先：不返回内容，但解释为何断开
        if ref.revoked:
            raise GoneError(
                f"固定引用 {ref.id} 已被撤权，不再返回内容",
                details=self._break_details(ref, "reference_revoked",
                                            ref.revoke_reason))
        # 2) 原稿作者撤权：固定快照也失效
        if ref.origin_manuscript is not None:
            manuscript = self.manuscripts.get(ref.origin_manuscript)
            if manuscript is not None and manuscript.revoked:
                raise GoneError(
                    f"固定引用 {ref.id} 的原稿作者已撤权，不再返回内容",
                    details=self._break_details(
                        ref, "manuscript_revoked",
                        manuscript.revoke_reason))
        if ref.snapshot is None:
            raise GoneError(
                f"固定引用 {ref.id} 缺少版本快照",
                details=self._break_details(ref, "snapshot_missing", ""))

        # 3) 旧站删稿不影响固定快照：仍可读原内容
        manuscript = (self.manuscripts.get(ref.origin_manuscript)
                      if ref.origin_manuscript else None)
        return {
            "status": "resolved",
            "reference_id": ref.id,
            "mode": "pinned",
            "snapshot": ref.snapshot,
            "manuscript_deleted": bool(manuscript and manuscript.deleted),
            "note": ("旧站稿件已删除，但固定引用在作者撤权前仍可读原版本"
                     if manuscript and manuscript.deleted
                     else "固定版本，不随后续编辑或别名变化而变化"),
        }

    def _resolve_follow_locked(self, ref: Reference) -> dict[str, Any]:
        if ref.revoked:
            raise GoneError(
                f"引用 {ref.id} 已被撤权",
                details=self._break_details(ref, "reference_revoked",
                                            ref.revoke_reason))
        if ref.legacy_id is not None:
            try:
                resolved = self.resolve_legacy(ref.legacy_id)
            except GoneError as exc:
                exc.details.update(self._break_details(
                    ref, exc.details.get("reason", "gone"), ""))
                raise
            return {
                "status": "resolved",
                "reference_id": ref.id,
                "mode": "follow",
                "via": "legacy_id",
                "legacy_id": ref.legacy_id,
                "alias_chain": resolved.get("alias_chain"),
                "chapter": resolved["chapter"],
            }

        chapter = self.chapters.get(ref.chapter_id or "")
        if chapter is None:
            raise GoneError(
                f"引用 {ref.id} 跟随的章节 {ref.chapter_id} 已不存在",
                details=self._break_details(ref, "chapter_missing", ""))
        return {
            "status": "resolved",
            "reference_id": ref.id,
            "mode": "follow",
            "via": "chapter_id",
            "chapter": chapter.to_dict(),
        }

    @staticmethod
    def _break_details(ref: Reference, reason: str,
                       revoke_reason: str) -> dict[str, Any]:
        return {
            "reference_id": ref.id,
            "mode": ref.mode,
            "reason": reason,
            "revoke_reason": revoke_reason,
            "created_at": ref.created_at,
            "revoked_at": ref.revoked_at,
            "explanation": (
                "该引用曾有效，但当前因「"
                + {"reference_revoked": "引用被撤权",
                   "manuscript_revoked": "原稿作者撤权",
                   "manuscript_deleted": "旧站稿件已删除",
                   "alias_chain_broken": "兼容别名链断裂",
                   "chapter_missing": "目标章节已不存在",
                   "snapshot_missing": "固定快照缺失"}.get(reason, reason)
                + "」而断开；历史登记信息保留以便解释。"),
        }

    def revoke_reference(self, ref_id: str,
                         reason: str = "") -> dict[str, Any]:
        with self._lock:
            ref = self.references.get(ref_id)
            if ref is None:
                raise NotFoundError(f"引用 {ref_id} 不存在")
            ref.revoked = True
            ref.revoked_at = _now()
            ref.revoke_reason = reason or "权利人撤权"
            self._persist_locked()
            return ref.to_dict()

    # ==================================================================
    # 协作校订：版本、改动落位与冲突
    # ==================================================================
    #
    # 每个版本是不可变的原文快照，``parent`` + ``ops`` 记录它相对父版本
    # 做了什么。``applied`` 记录这批改动**获准时**在父版本中实际覆盖的
    # 区间与替换文本长度；冲突判定只看这些历史区间，正文事后改回也不会
    # 让一次已经发生的冲突消失。

    def _require_collaboration(self, chapter_id: str) -> Collaboration:
        collab = self.collaborations.get(chapter_id)
        if collab is not None:
            return collab
        if chapter_id not in self.chapters:
            raise NotFoundError(f"章节 {chapter_id} 不存在")
        raise ManualError(
            f"章节 {chapter_id} 尚未启用协作校订",
            code="collaboration_disabled", http_status=404)

    def _get_revision_locked(self, chapter_id: str,
                             revision_id: str) -> EditRevision:
        revision = self.revisions.get(chapter_id, {}).get(revision_id)
        if revision is None:
            raise NotFoundError(
                f"章节 {chapter_id} 没有版本 {revision_id}")
        return revision

    def enable_collaboration(self, chapter_id: str,
                             enabled_by: str = "") -> dict[str, Any]:
        """从章节当前正文启用校订，并把它作为第一版。"""
        with self._lock:
            chapter = self.get_chapter(chapter_id)
            existing = self.collaborations.get(chapter_id)
            if existing is not None:
                current = self._get_revision_locked(
                    chapter_id, existing.current_revision_id or "")
                return {**existing.to_dict(),
                        "already_enabled": True,
                        "current_revision": {**current.to_dict(),
                                             "content": current.content},
                        "chapter_content": chapter.content}

            collab = Collaboration(chapter_id=chapter_id, enabled_at=_now(),
                                   base_content=chapter.content,
                                   enabled_by=enabled_by)
            revision = EditRevision(
                id=_new_id("rev"), chapter_id=chapter_id, number=1,
                parent=None, ops=[], content=chapter.content)
            self.collaborations[chapter_id] = collab
            self.revisions.setdefault(chapter_id, {})[revision.id] = revision
            self.revision_order.setdefault(chapter_id, []).append(revision.id)
            collab.current_revision_id = revision.id
            self._persist_locked()
            return {**collab.to_dict(),
                    "already_enabled": False,
                    "current_revision": {**revision.to_dict(),
                                         "content": revision.content},
                    "chapter_content": chapter.content}

    def get_collaboration(self, chapter_id: str) -> dict[str, Any]:
        with self._lock:
            collab = self._require_collaboration(chapter_id)
            current = self._get_revision_locked(
                chapter_id, collab.current_revision_id or "")
            return {
                **collab.to_dict(),
                "chapter_content": self.chapters[chapter_id].content,
                "current_revision": current.to_dict(),
                "revisions": self._revision_summaries_locked(chapter_id),
            }

    def list_revisions(self, chapter_id: str) -> dict[str, Any]:
        with self._lock:
            collab = self._require_collaboration(chapter_id)
            return {
                "chapter_id": chapter_id,
                "current_revision_id": collab.current_revision_id,
                "revisions": self._revision_summaries_locked(chapter_id),
            }

    def _revision_summaries_locked(self, chapter_id: str) -> list[dict[str, Any]]:
        return [
            self.revisions[chapter_id][rid].to_dict()
            for rid in self.revision_order.get(chapter_id, [])
            if rid in self.revisions.get(chapter_id, {})
        ]

    def get_revision(self, chapter_id: str,
                     revision_id: str) -> dict[str, Any]:
        """按版本读取原文，包括启用校订那一刻的首版。"""
        with self._lock:
            collab = self._require_collaboration(chapter_id)
            revision = self._get_revision_locked(chapter_id, revision_id)
            return {
                **revision.to_dict(),
                "content": revision.content,
                "current": collab.current_revision_id == revision.id,
            }

    # ----- 改动落位 -------------------------------------------------------

    @staticmethod
    def _ops_in_parent(revision: EditRevision) -> list[tuple[int, int, int]]:
        """版本相对父版本的实际改动范围：(start, end, new_len)。"""
        return [(s["start"], s["end"], s["new_len"]) for s in revision.applied]

    @staticmethod
    def _op_conflicts(op: EditOp, spans: list[tuple[int, int, int]]) -> Optional[str]:
        """同批/跨版本改动之间的冲突判定（插入端点也算落入替换范围）。"""
        for start, end, _ in spans:
            if op.start == op.end:  # 插入
                if start == end:
                    if op.start == start:
                        return "duplicate_insertion"
                elif start <= op.start <= end:
                    return "insertion_inside_replacement"
            else:  # 替换
                if start < end and max(op.start, start) < min(op.end, end):
                    return "overlapping_replacements"
                if start == end and op.start <= start <= op.end:
                    return "insertion_inside_replacement"
        return None

    def _chain_locked(self, chapter_id: str, base: str,
                      current_id: str) -> list[EditRevision]:
        """``base`` 到 ``current`` 之间依次获准的版本（不含 base 本身）。"""
        path: list[EditRevision] = []
        node = self._get_revision_locked(chapter_id, current_id)
        guard = 0
        while node.id != base:
            guard += 1
            if node.parent is None or guard > 100000:
                raise ManualError(
                    f"版本 {base} 不在当前版本 {current_id} 的历史上，"
                    "无法把改动落位到当前原文",
                    code="revision_not_ancestor", http_status=409)
            path.append(node)
            node = self._get_revision_locked(chapter_id, node.parent)
        path.reverse()
        return path

    def _rebase_ops_locked(self, chapter_id: str, base: str,
                           ops: list[EditOp]) -> list[EditOp]:
        """把基于旧版本 ``base`` 的改动映射到当前版本的坐标。

        逐版本地把区间沿父链搬运：与路径上任一已获准改动的实际范围冲突
        即整体拒绝；否则按该版本的替换长度差调整坐标。
        """
        collab = self._require_collaboration(chapter_id)
        current_id = collab.current_revision_id or ""
        if base == current_id:
            return ops

        path = self._chain_locked(chapter_id, base, current_id)

        mapped = list(ops)
        for revision in path:  # 按获准顺序逐版落位
            spans = self._ops_in_parent(revision)
            for op in mapped:
                reason = self._op_conflicts(op, spans)
                if reason is not None:
                    raise ConflictError(
                        "改动与之后获准的改动冲突，无法落到当前原文",
                        code="edit_conflict",
                        details={"conflict_reason": reason,
                                 "conflicting_revision": revision.id,
                                 "op": op.to_dict()})
            new_mapped: list[EditOp] = []
            for op in mapped:
                if op.start == op.end:
                    point, keep = _map_insertion(op.start, spans)
                    if not keep:  # 冲突检查已覆盖，这里只是防御
                        raise ConflictError(
                            "插入点落入之后获准的替换范围",
                            code="edit_conflict",
                            details={"conflict_reason":
                                     "insertion_inside_replacement"})
                    new_mapped.append(EditOp(point, point, op.text))
                else:
                    span = _map_segment(op.start, op.end, spans)
                    if span is None:  # 冲突检查已覆盖，这里只是防御
                        raise ConflictError(
                            "替换区间与之后获准的改动相交",
                            code="edit_conflict",
                            details={"conflict_reason":
                                     "overlapping_replacements"})
                    new_mapped.append(EditOp(span[0], span[1], op.text))
            mapped = new_mapped

        mapped = _sort_ops(mapped)
        # 同一批改动可能在映射后落到同一位置（原先不相邻的两次插入被
        # 映射到一起），需要重新做冲突校验
        _conflicts_within(mapped)
        return mapped

    def submit_edit(self, chapter_id: str, base_revision: str,
                    ops: list[Any], author: str = "") -> dict[str, Any]:
        """以 ``base_revision`` 为依据提交一批改动，整体接纳或拒绝。"""
        normalised = _sort_ops(_normalise_ops(ops))
        if not normalised:
            raise ManualError("改动列表不能为空", code="empty_ops")
        _conflicts_within(normalised)

        with self._lock:
            collab = self._require_collaboration(chapter_id)
            base = base_revision or collab.current_revision_id or ""
            base_obj = self._get_revision_locked(chapter_id, base)
            _check_within(normalised, len(base_obj.content),
                          "op_out_of_range")

            landed = self._rebase_ops_locked(chapter_id, base, normalised)
            current_id = collab.current_revision_id or ""
            current = self._get_revision_locked(chapter_id, current_id)
            _check_within(landed, len(current.content), "op_out_of_range")
            new_content, applied = apply_ops(current.content, landed)

            number = len(self.revision_order.get(chapter_id, [])) + 1
            revision = EditRevision(
                id=_new_id("rev"), chapter_id=chapter_id, number=number,
                parent=current_id, ops=landed, content=new_content,
                applied=[{"start": start, "end": end, "new_len": new_len}
                         for start, end, new_len in applied])
            self.revisions[chapter_id][revision.id] = revision
            self.revision_order[chapter_id].append(revision.id)
            collab.current_revision_id = revision.id
            self.chapters[chapter_id].content = new_content

            affected = self._apply_revision_to_translations_locked(
                chapter_id, revision)
            self._persist_locked()
            return {
                "accepted": True,
                "chapter_id": chapter_id,
                "revision_id": revision.id,
                "number": revision.number,
                "base_revision_id": base,
                "author": author,
                "applied_ops": [dict(span) for span in revision.applied],
                "chapter_content": new_content,
                "revision": revision.to_dict(),
                "affected_translations": affected,
            }

    # ==================================================================
    # 译文与审核
    # ==================================================================

    def submit_translation(self, chapter_id: str, language: str,
                           text: str, start: int, end: int,
                           revision_id: Optional[str] = None,
                           translator: str = "") -> dict[str, Any]:
        """按章节、语言、原文版本与非空区间提交译文。"""
        if not isinstance(language, str) or not language.strip():
            raise ManualError("language 不能为空", code="missing_field")
        if not isinstance(text, str) or text == "":
            raise ManualError("译文不能为空", code="invalid_translation")
        if not isinstance(start, int) or not isinstance(end, int):
            raise ManualError("start/end 必须是整数", code="invalid_translation")
        if start < 0 or end <= start:
            raise ManualError("必须提交非空区间 [start, end)",
                              code="invalid_translation")

        with self._lock:
            collab = self._require_collaboration(chapter_id)
            base = revision_id or collab.current_revision_id or ""
            source_rev = self._get_revision_locked(chapter_id, base)
            if end > len(source_rev.content):
                raise ManualError(
                    f"区间 [{start}, {end}) 超出版本 {base} 的正文长度 "
                    f"{len(source_rev.content)}", code="translation_out_of_range")

            current_id = collab.current_revision_id or ""
            current = self._get_revision_locked(chapter_id, current_id)
            mapped = self._rebase_segment_locked(chapter_id, base,
                                                 start, end)
            if mapped is None:
                raise ConflictError(
                    "该区间已被之后的改动覆盖，译文无法落到当前原文",
                    code="translation_stale",
                    details={"revision_id": base})
            cur_start, cur_end = mapped
            source_text = current.content[cur_start:cur_end]

            translation = Translation(
                id=_new_id("tr"), chapter_id=chapter_id, language=language,
                revision_id=current_id, start=cur_start, end=cur_end,
                source_text=source_text, text=text, translator=translator,
            )
            self.translations[translation.id] = translation
            self.translations_by_chapter.setdefault(chapter_id, {}) \
                .setdefault(language, set()).add(translation.id)
            self._persist_locked()
            return translation.to_dict()

    def _rebase_segment_locked(self, chapter_id: str, base: str,
                               start: int, end: int
                               ) -> Optional[tuple[int, int]]:
        """把旧版本上的片段搬到当前版本；与后续改动相交则返回 None。"""
        collab = self._require_collaboration(chapter_id)
        current_id = collab.current_revision_id or ""
        if base == current_id:
            return start, end

        path = self._chain_locked(chapter_id, base, current_id)

        span: Optional[tuple[int, int]] = (start, end)
        for revision in path:  # 按获准顺序逐版落位
            if span is None:
                break
            span = _map_segment(span[0], span[1],
                                self._ops_in_parent(revision))
        return span

    def list_translations(self, chapter_id: str,
                          language: Optional[str] = None,
                          status: Optional[str] = None) -> dict[str, Any]:
        with self._lock:
            self._require_collaboration(chapter_id)
            wanted = None
            if status is not None:
                wanted = _STATUS_ALIASES.get(status)
                if wanted is None:
                    raise ManualError(
                        f"未知状态 {status}；可用：pending/approved/"
                        "rejected/superseded/stale",
                        code="invalid_status")
            by_language = self.translations_by_chapter.get(chapter_id, {})
            languages = [language] if language else sorted(by_language)
            items: list[dict[str, Any]] = []
            for lang in languages:
                for tid in by_language.get(lang, set()):
                    translation = self.translations.get(tid)
                    if translation is None:
                        continue
                    if wanted is not None and translation.status != wanted:
                        continue
                    items.append(translation.to_dict())
            items.sort(key=lambda item: (item["language"], item["start"],
                                         item["created_at"]))
            return {
                "chapter_id": chapter_id,
                "revision_id": self.collaborations[chapter_id]
                .current_revision_id,
                "translations": items,
            }

    def get_translation(self, chapter_id: str,
                        translation_id: str) -> dict[str, Any]:
        with self._lock:
            self._require_collaboration(chapter_id)
            translation = self.translations.get(translation_id)
            if translation is None or translation.chapter_id != chapter_id:
                raise NotFoundError(f"译文 {translation_id} 不存在")
            return translation.to_dict()

    def approve_translation(self, chapter_id: str, translation_id: str,
                            reviewer: str = "",
                            supersedes: Optional[str] = None
                            ) -> dict[str, Any]:
        """通过译文；可显式替代一条区间完全相同的有效已审译段。"""
        with self._lock:
            self._require_collaboration(chapter_id)
            translation = self.translations.get(translation_id)
            if translation is None or translation.chapter_id != chapter_id:
                raise NotFoundError(f"译文 {translation_id} 不存在")
            if translation.status == "approved":
                return translation.to_dict()
            if translation.status != "pending":
                raise ConflictError(
                    f"译文状态为 {translation.status}，不能通过",
                    code="translation_not_reviewable",
                    details={"status": translation.status})

            overlapping = self._overlapping_approved_locked(translation)
            replacement: Optional[Translation] = None
            if overlapping:
                if supersedes is None:
                    raise ConflictError(
                        "同语言已有重叠的已审译段；如需替换请显式指定 "
                        "supersedes",
                        code="overlapping_translation",
                        details={"overlapping": [
                            {"translation_id": t.id, "start": t.start,
                             "end": t.end} for t in overlapping]})
                candidate = self.translations.get(supersedes)
                if (candidate is None
                        or candidate.chapter_id != chapter_id
                        or candidate.language != translation.language
                        or candidate.status != "approved"
                        or (candidate.start, candidate.end)
                        != (translation.start, translation.end)):
                    raise ConflictError(
                        "supersedes 必须指向同语言、仍有效且当前区间完全相同"
                        "的已审译段",
                        code="invalid_supersede_target")
                others = [t for t in overlapping if t.id != candidate.id]
                if others:
                    raise ConflictError(
                        "除被替代的译段外仍有重叠的已审译段，拒绝通过",
                        code="overlapping_translation",
                        details={"overlapping": [
                            {"translation_id": t.id, "start": t.start,
                             "end": t.end} for t in others]})
                replacement = candidate

            if replacement is not None:
                replacement.status = "superseded"
                replacement.superseded_by = translation.id
                replacement.superseded_at = _now()
            translation.status = "approved"
            translation.decided_at = _now()
            translation.reviewed_by = reviewer or translation.reviewed_by
            self._persist_locked()
            return {
                **translation.to_dict(),
                "superseded": replacement.to_dict() if replacement else None,
            }

    def reject_translation(self, chapter_id: str, translation_id: str,
                           reviewer: str = "", reason: str = ""
                           ) -> dict[str, Any]:
        with self._lock:
            self._require_collaboration(chapter_id)
            translation = self.translations.get(translation_id)
            if translation is None or translation.chapter_id != chapter_id:
                raise NotFoundError(f"译文 {translation_id} 不存在")
            if translation.status not in {"pending", "approved"}:
                raise ConflictError(
                    f"译文状态为 {translation.status}，不能驳回",
                    code="translation_not_reviewable",
                    details={"status": translation.status})
            translation.status = "rejected"
            translation.decided_at = _now()
            translation.reviewed_by = reviewer or translation.reviewed_by
            if reason:
                translation.note = reason
            self._persist_locked()
            return translation.to_dict()

    def _overlapping_approved_locked(self,
                                     translation: Translation
                                     ) -> list[Translation]:
        result: list[Translation] = []
        ids = self.translations_by_chapter.get(
            translation.chapter_id, {}).get(translation.language, set())
        for tid in ids:
            other = self.translations.get(tid)
            if (other is None or other.id == translation.id
                    or other.status != "approved"):
                continue
            if max(other.start, translation.start) < min(other.end,
                                                         translation.end):
                result.append(other)
        return result

    def _apply_revision_to_translations_locked(
            self, chapter_id: str, revision: EditRevision
    ) -> list[dict[str, Any]]:
        """按新版本的实际改动范围失效或平移译文。

        - 替换区间与片段相交，或插入点落在片段内部 -> 失效（stale）；
        - 插入在片段外或边界上 -> 只平移，插入的字不计入原片段；
        - 片段整体位于改动之后 -> 平移到新版本坐标。
        失效不可逆：原文之后改回也不恢复资格。
        """
        spans = self._ops_in_parent(revision)
        if not spans:
            return []
        changed: list[dict[str, Any]] = []
        for language, ids in self.translations_by_chapter.get(
                chapter_id, {}).items():
            for tid in list(ids):
                translation = self.translations.get(tid)
                if translation is None:
                    continue
                if translation.status not in _LIVE_TRANSLATION_STATES:
                    continue
                mapped = _map_segment(translation.start, translation.end,
                                      spans)
                if mapped is None:
                    translation.status = "stale"
                    translation.stale_reason = (
                        f"源文版本 {revision.id} 改动了该译段覆盖的原文")
                    translation.decided_at = _now()
                    translation.revision_id = revision.id
                    changed.append(translation.to_dict())
                    continue
                if (mapped != (translation.start, translation.end)
                        or translation.revision_id != revision.id):
                    translation.start, translation.end = mapped
                    translation.revision_id = revision.id
                    translation.source_text = \
                        revision.content[mapped[0]:mapped[1]]
                    changed.append(translation.to_dict())
        return changed

    # ==================================================================
    # 读者视图
    # ==================================================================

    def read_chapter(self, chapter_id: str,
                     language: Optional[str] = None) -> dict[str, Any]:
        """同一当前版本的正文与有效已审译段。"""
        with self._lock:
            collab = self._require_collaboration(chapter_id)
            current_id = collab.current_revision_id or ""
            current = self._get_revision_locked(chapter_id, current_id)
            by_language = self.translations_by_chapter.get(chapter_id, {})
            languages = [language] if language else sorted(by_language)
            segments: list[dict[str, Any]] = []
            for lang in languages:
                for tid in by_language.get(lang, set()):
                    translation = self.translations.get(tid)
                    if (translation is None
                            or translation.status != "approved"
                            or translation.revision_id != current_id):
                        continue
                    segments.append({
                        "translation_id": translation.id,
                        "language": translation.language,
                        "revision_id": current_id,
                        "start": translation.start,
                        "end": translation.end,
                        "source_text": translation.source_text,
                        "text": translation.text,
                    })
            segments.sort(key=lambda seg: (seg["language"], seg["start"],
                                           seg["end"]))
            return {
                "chapter_id": chapter_id,
                "revision_id": current_id,
                "revision_number": current.number,
                "content": current.content,
                "translations": segments,
            }

    # ==================================================================
    # 持久化
    # ==================================================================

    @staticmethod
    def _chapter_from(data: dict[str, Any]) -> Chapter:
        return Chapter(**data)

    @staticmethod
    def _alias_from(data: dict[str, Any]) -> Alias:
        return Alias(**data)

    @staticmethod
    def _manuscript_from(data: dict[str, Any]) -> Manuscript:
        return Manuscript(**data)

    @staticmethod
    def _reference_from(data: dict[str, Any]) -> Reference:
        return Reference(**data)

    @staticmethod
    def _translation_from(data: dict[str, Any]) -> Translation:
        fields = {k: v for k, v in data.items()
                  if k in Translation.__dataclass_fields__
                  and k != "translation_id"}
        fields["id"] = data.get("id") or data["translation_id"]
        return Translation(**fields)

    def _revision_from(self, data: dict[str, Any]) -> EditRevision:
        return EditRevision(
            id=data["revision_id"], chapter_id=data["chapter_id"],
            number=data["number"], parent=data.get("parent"),
            ops=[EditOp(**op) for op in data.get("ops", [])],
            content=data.get("content", ""),
            applied=[dict(span) for span in data.get("applied", [])],
            created_at=data.get("created_at") or _now())

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "version": 1,
                "chapters": [c.to_dict() for c in self.chapters.values()],
                "aliases": [a.to_dict() for a in self.aliases.values()],
                "split_candidates": {
                    legacy: list(ids)
                    for legacy, ids in self.split_candidates.items()},
                "manuscripts": [m.to_dict()
                                for m in self.manuscripts.values()],
                "references": [r.to_dict()
                               for r in self.references.values()],
                "groups": list(self.groups),
                "collaborations": [c.to_dict()
                                   for c in self.collaborations.values()],
                "revision_order": {cid: list(ids) for cid, ids in
                                   self.revision_order.items()},
                "revisions": {
                    cid: [{**self.revisions[cid][rid].to_dict(),
                           "content": self.revisions[cid][rid].content}
                          for rid in order
                          if rid in self.revisions.get(cid, {})]
                    for cid, order in self.revision_order.items()},
                "translations": [t.to_dict()
                                 for t in self.translations.values()],
                "offline": self.offline.snapshot(),
                "works": self.works.snapshot(),
            }

    def restore(self, data: dict[str, Any]) -> None:
        with self._lock:
            self.chapters = {
                c["id"]: self._chapter_from(c) for c in data.get("chapters", [])}
            self.aliases = {
                a["alias_name"]: self._alias_from(a)
                for a in data.get("aliases", [])}
            self.split_candidates = {
                legacy: list(ids) for legacy, ids in
                data.get("split_candidates", {}).items()}
            self.manuscripts = {
                m["legacy_id"]: self._manuscript_from(m)
                for m in data.get("manuscripts", [])}
            self.references = {
                r["id"]: self._reference_from(r)
                for r in data.get("references", [])}
            self.groups = list(data.get("groups", []))
            self.collaborations = {}
            self.revisions = {}
            self.revision_order = {}
            self.translations = {}
            self.translations_by_chapter = {}
            for c in data.get("collaborations", []):
                fields = {k: v for k, v in c.items()
                          if k in Collaboration.__dataclass_fields__}
                self.collaborations[c["chapter_id"]] = Collaboration(**fields)
            for cid, items in data.get("revisions", {}).items():
                self.revisions[cid] = {}
                for item in items:
                    revision = self._revision_from(item)
                    self.revisions[cid][revision.id] = revision
            self.revision_order = {
                cid: list(ids) for cid, ids in
                data.get("revision_order", {}).items()}
            for item in data.get("translations", []):
                translation = self._translation_from(item)
                self.translations[translation.id] = translation
                self.translations_by_chapter.setdefault(
                    translation.chapter_id, {}).setdefault(
                        translation.language, set()).add(translation.id)
            # 离线清单 / 撤回 / 终端单号与回执（旧快照无此键时保持空态）
            self.offline.restore(data.get("offline"))
            # 检修工单 / 设备占用周期（旧快照无此键时保持空态）
            self.works.restore(data.get("works"))

    def load(self) -> bool:
        """从 ``persist_path`` 恢复状态；文件不存在时返回 False。"""
        if not self._persist_path:
            return False
        try:
            with open(self._persist_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except FileNotFoundError:
            return False
        except (OSError, json.JSONDecodeError) as exc:
            raise ManualError(f"无法读取持久化文件：{exc}",
                              code="persist_load_failed", http_status=500)
        self.restore(data)
        return True

    def _persist_locked(self) -> None:
        if not self._persist_path:
            return
        payload = self.snapshot()  # 可重入锁
        directory = os.path.dirname(os.path.abspath(self._persist_path))
        os.makedirs(directory, exist_ok=True)
        tmp_path = f"{self._persist_path}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, self._persist_path)

    def persist(self) -> None:
        with self._lock:
            self._persist_locked()

    def set_persist_path(self, path: Optional[str]) -> None:
        with self._lock:
            self._persist_path = path

"""领域核心：章节、兼容别名、稿件生命周期、外部引用与整组原子切换。

线程安全：全部读写都在 ``RLock`` 内完成。公开站一次切换一整组别名，
暂定图先完整校验（目标存在、无自环、全图无环），任一失败整组拒绝、
线上状态不变，因此外部引用不可能观察到中间态的重定向循环。
"""

from __future__ import annotations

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


_VALID_ALIAS_KINDS = {"mainline", "migration"}
_VALID_REF_MODES = {"pinned", "follow"}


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
            return manuscript.to_dict()

    def delete_manuscript(self, legacy_id: str) -> dict[str, Any]:
        """旧站删除自己持有的稿件。固定快照不受影响，直到作者撤权。"""
        with self._lock:
            manuscript = self._require_manuscript(legacy_id)
            if not manuscript.deleted:
                manuscript.deleted = True
                manuscript.deleted_at = _now()
            return manuscript.to_dict()

    def revoke_manuscript(self, legacy_id: str,
                          reason: str = "") -> dict[str, Any]:
        """作者撤权：撤权后所有基于该稿件的固定引用不再返回正文。"""
        with self._lock:
            manuscript = self._require_manuscript(legacy_id)
            manuscript.revoked = True
            manuscript.revoked_at = _now()
            manuscript.revoke_reason = reason or "作者撤权"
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
            return ref.to_dict()

"""离线清单发布、章版永久撤回与终端领单/回执同步领域。

本模块在既有 :class:`manual_service.store.Store`（章节、原文版本
``EditRevision``、RLock、JSON 持久化）之上实现现场终端离线分发所需的
全部协议语义：

* 出版人员按「产品线 + 现有章号 + 原文版本号」发布**完整**离线清单；
  每个章在一份清单中至多一版，只能选本产品线的版本；发布时把正文快照
  进清单条目，之后编辑继续校订原文不会改变已发布清单。
* 章版可被**永久撤回**：立即退出当前有效清单，之后既不能再被选入新清单，
  也不能从离线分发下载接口取得正文。普通换版后，未撤回的旧版仍可重新发布。
* 终端以唯一编号登记到一条产品线，重复登记幂等且不重置进度。
* 每次领单带客户端请求号：新请求签发全局唯一、对该终端严格递增的单号；
  同请求号在「清单状态 + 终端最新确认进度」未变时重领返回**原单**，
  任一变化返回 ``request_expired``（409），旧单仍可迟交回执。
* 每一单都是面向「该终端全部可能安装状态」的原子对账单：新装版替换同章
  旧版、移出清单且仍可能存在的章给明确删除；某章在所有可能状态里都已是
  目标版时不重发正文。终端可跳过中间单，只应用单号更大的单。
* 撤回影响分析用「订单动作 + 回执强制应用」的可达性 DP：只有回执足以让
  错版在所有一致历史中都不可能残留时才判 ``cleared``；签发清除单未回执、
  或旧回执之后仍可能装上错版（例如旧版被重新发布）都判 ``pending_clear``。

并发一致性：所有签发 / 撤回 / 回执都在 Store 的同一把 ``RLock`` 临界区内
完成，因此撤回前签出的单必然被计入可能持有范围，撤回后签出的单不可能
携带被撤回章版正文。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Optional

from .store import (
    ConflictError,
    ManualError,
    NotFoundError,
    _new_id,
    _now,
)

# 撤回报告里的规范状态码；同时给出中文标签与布尔字段，方便不同调用方消费。
STATUS_PENDING = "pending_clear"
STATUS_CLEARED = "cleared"
STATUS_ZH = {
    STATUS_PENDING: "待清除",
    STATUS_CLEARED: "已清除",
}


def edition_key(chapter_id: str, source_version: int) -> str:
    """章版的稳定身份：章号 + 原文版本号（章内版本号）。"""
    return f"{chapter_id}#v{source_version}"


def deterministic_edition_id(product_line: str, chapter_id: str,
                              source_version: int) -> str:
    digest = hashlib.sha1(
        f"{product_line}\x00{chapter_id}\x00v{source_version}".encode("utf-8")
    ).hexdigest()[:12]
    return f"edt_{digest}"


def _as_version(value: Any) -> Optional[int]:
    """把版本号引用归一为 int；接受 int 与纯数字字符串，拒绝布尔/非法值。"""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ManualError("原文版本号必须是整数", code="invalid_version")
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        text = value.strip()
        if text.lstrip("-").isdigit():
            return int(text)
    raise ManualError(f"原文版本号必须是整数，收到 {value!r}",
                      code="invalid_version")


def _pick(body: dict[str, Any], *keys: str, default: Any = None) -> Any:
    """从请求体里按候选键名取第一个存在且非 None 的值（兼容字段命名）。"""
    for key in keys:
        if key in body and body[key] is not None:
            return body[key]
    return default


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------


@dataclass
class ManifestEntry:
    """离线清单中的一个章版选稿（正文在发布时快照，此后与编辑流无关）。"""

    chapter_id: str
    chapter_title: str
    edition_id: str
    edition_key: str
    source_version: int
    revision_id: Optional[str]
    content: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "chapter_id": self.chapter_id,
            "chapter_title": self.chapter_title,
            "edition_id": self.edition_id,
            "edition_key": self.edition_key,
            "source_version": self.source_version,
            "version": self.source_version,
            "revision_number": self.source_version,
            "revision_id": self.revision_id,
            "content": self.content,
        }


@dataclass
class Manifest:
    """一次完整清单发布（不可变历史记录）。当前有效清单 = 最新发布且过滤掉
    永久撤回章版后的条目。"""

    id: str
    product_line: str
    version: int
    published_at: str
    entries: list[ManifestEntry]
    published_by: str = ""
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "manifest_id": self.id,
            "id": self.id,
            "product_line": self.product_line,
            "version": self.version,
            "manifest_version": self.version,
            "published_at": self.published_at,
            "published_by": self.published_by,
            "note": self.note,
            "entries": [e.to_dict() for e in self.entries],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Manifest":
        return cls(
            id=data.get("id") or data["manifest_id"],
            product_line=data["product_line"],
            version=data["version"],
            published_at=data.get("published_at") or _now(),
            entries=[ManifestEntry(**{
                k: v for k, v in e.items()
                if k in ManifestEntry.__dataclass_fields__
            }) for e in data.get("entries", [])],
            published_by=data.get("published_by", ""),
            note=data.get("note", ""),
        )


@dataclass
class EditionInfo:
    """离线分发目录里的章版档案（按 产品线+章号+原文版本号 稳定标识）。"""

    edition_id: str
    product_line: str
    chapter_id: str
    edition_key: str
    source_version: int
    revision_id: Optional[str]
    title: str
    content: str
    created_at: str = field(default_factory=_now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "product_line": self.product_line,
            "chapter_id": self.chapter_id,
            "edition_key": self.edition_key,
            "source_version": self.source_version,
            "version": self.source_version,
            "revision_id": self.revision_id,
            "title": self.title,
            "content": self.content,
            "created_at": self.created_at,
            "withdrawn": False,  # 由服务层在序列化时覆盖
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "EditionInfo":
        fields = {k: v for k, v in data.items()
                  if k in cls.__dataclass_fields__}
        return cls(**fields)


@dataclass
class Withdrawal:
    """一次永久撤回事件及其影响分析所需的身份快照。"""

    id: str
    edition_key: str
    edition_id: str
    product_line: str
    chapter_id: str
    source_version: int
    revision_id: Optional[str]
    edition: dict[str, Any]
    reason: str
    withdrawn_by: str
    withdrawn_at: str
    #: 撤回临界区结束时的全局单号序列；此前签出的单都可能携带错版。
    order_seq_at_withdrawal: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "withdrawal_id": self.id,
            "id": self.id,
            "edition_key": self.edition_key,
            "edition_id": self.edition_id,
            "product_line": self.product_line,
            "chapter_id": self.chapter_id,
            "source_version": self.source_version,
            "version": self.source_version,
            "revision_id": self.revision_id,
            "edition": self.edition,
            "reason": self.reason,
            "withdrawn_by": self.withdrawn_by,
            "withdrawn_at": self.withdrawn_at,
            "order_seq_at_withdrawal": self.order_seq_at_withdrawal,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Withdrawal":
        fields = {k: v for k, v in data.items()
                  if k in cls.__dataclass_fields__}
        return cls(**fields)


@dataclass
class RequestRecord:
    """终端某次领单请求号 -> 当时签发的原单与清单/确认指纹。"""

    request_id: str
    order_no: int
    fingerprint: str
    created_at: str = field(default_factory=_now)

    def to_dict(self) -> dict[str, Any]:
        return {"request_id": self.request_id, "order_no": self.order_no,
                "fingerprint": self.fingerprint, "created_at": self.created_at}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "RequestRecord":
        return cls(request_id=data["request_id"], order_no=int(data["order_no"]),
                   fingerprint=data["fingerprint"],
                   created_at=data.get("created_at") or _now())


@dataclass
class Receipt:
    """终端按单号提交的安装回执（重复回执幂等）。"""

    order_no: int
    received_at: str
    status: str = "installed"
    reported_installed: list[dict[str, Any]] = field(default_factory=list)
    reported_deleted: list[str] = field(default_factory=list)
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_no": self.order_no,
            "order_number": self.order_no,
            "received_at": self.received_at,
            "status": self.status,
            "reported_installed": self.reported_installed,
            "reported_deleted": self.reported_deleted,
            "note": self.note,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Receipt":
        return cls(
            order_no=int(data["order_no"]),
            received_at=data.get("received_at") or _now(),
            status=data.get("status", "installed"),
            reported_installed=data.get("reported_installed", []),
            reported_deleted=data.get("reported_deleted", []),
            note=data.get("note", ""),
        )


@dataclass
class Terminal:
    terminal_id: str
    product_line: str
    registered_at: str = field(default_factory=_now)
    name: str = ""
    #: 已收到回执的最大单号（乱序/重复回执都不会让它倒退）。
    confirmed_order_no: int = 0
    #: 该终端签出的全部单号，严格按签发顺序（单号递增）。
    order_nos: list[int] = field(default_factory=list)
    requests: dict[str, RequestRecord] = field(default_factory=dict)
    receipts: dict[int, Receipt] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "terminal_id": self.terminal_id,
            "product_line": self.product_line,
            "registered_at": self.registered_at,
            "name": self.name,
            "confirmed_order_no": self.confirmed_order_no,
            "order_nos": list(self.order_nos),
            "requests": [r.to_dict() for r in self.requests.values()],
            "receipts": [r.to_dict() for r in self.receipts.values()],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Terminal":
        return cls(
            terminal_id=data["terminal_id"],
            product_line=data["product_line"],
            registered_at=data.get("registered_at") or _now(),
            name=data.get("name", ""),
            confirmed_order_no=int(data.get("confirmed_order_no", 0)),
            order_nos=[int(n) for n in data.get("order_nos", [])],
            requests={r["request_id"]: RequestRecord.from_dict(r)
                      for r in data.get("requests", [])},
            receipts={int(r["order_no"]): Receipt.from_dict(r)
                      for r in data.get("receipts", [])},
        )


@dataclass
class OrderInstall:
    """单中的一个待安装章版；``content is None`` 表示该正文在所有可能状态里
    都已在终端本地，按协议不重发正文，只给版本标记。"""

    chapter_id: str
    chapter_title: str
    edition_id: str
    edition_key: str
    source_version: int
    revision_id: Optional[str]
    content: Optional[str]
    content_omitted: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "chapter_id": self.chapter_id,
            "chapter_title": self.chapter_title,
            "edition_id": self.edition_id,
            "edition_key": self.edition_key,
            "source_version": self.source_version,
            "version": self.source_version,
            "revision_number": self.source_version,
            "revision_id": self.revision_id,
            "content": self.content,
            "body": self.content,
            "content_omitted": self.content_omitted,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "OrderInstall":
        fields = {k: v for k, v in data.items()
                  if k in cls.__dataclass_fields__}
        return cls(**fields)


@dataclass
class Order:
    """发给某终端的一张原子对账单（不可变，可迟交回执、可按请求号重放）。"""

    order_no: int
    order_id: str
    terminal_id: str
    request_id: str
    issued_at: str
    state_version: int
    product_line: str
    manifest_id: Optional[str]
    fingerprint: str
    installs: list[OrderInstall]
    deletes: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_no": self.order_no,
            "order_id": self.order_id,
            "terminal_id": self.terminal_id,
            "request_id": self.request_id,
            "issued_at": self.issued_at,
            "state_version": self.state_version,
            "product_line": self.product_line,
            "manifest_id": self.manifest_id,
            "fingerprint": self.fingerprint,
            "installs": [i.to_dict() for i in self.installs],
            "deletes": list(self.deletes),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Order":
        return cls(
            order_no=int(data["order_no"]),
            order_id=data.get("order_id") or f"ord-{data['order_no']}",
            terminal_id=data["terminal_id"],
            request_id=data["request_id"],
            issued_at=data.get("issued_at") or _now(),
            state_version=int(data.get("state_version", 0)),
            product_line=data["product_line"],
            manifest_id=data.get("manifest_id"),
            fingerprint=data.get("fingerprint", ""),
            installs=[OrderInstall.from_dict(i)
                      for i in data.get("installs", [])],
            deletes=[str(c) for c in data.get("deletes", [])],
        )


# ---------------------------------------------------------------------------
# 领域服务
# ---------------------------------------------------------------------------


class OfflineService:
    """离线清单 / 撤回 / 终端同步。所有公共方法在宿主 Store 的 RLock 内执行。"""

    def __init__(self, host: Any) -> None:
        self.host = host
        self.order_seq: int = 0
        #: product_line -> 清单状态版本（每次发布 / 撤回 +1，驱动请求号过期）
        self.state_versions: dict[str, int] = {}
        self.manifests: dict[str, Manifest] = {}
        self.manifest_order: list[str] = []
        self.current_manifest_ids: dict[str, str] = {}  # line -> manifest_id
        self.editions: dict[str, EditionInfo] = {}
        #: edition_key -> Withdrawal（永久撤回黑名单）
        self.withdrawn: dict[str, Withdrawal] = {}
        self.withdrawals: dict[str, Withdrawal] = {}
        self.withdrawal_order: list[str] = []
        self.terminals: dict[str, Terminal] = {}
        self.orders: dict[int, Order] = {}

    # ----- 持久化 -----------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        return {
            "order_seq": self.order_seq,
            "state_versions": dict(self.state_versions),
            "manifests": [self.manifests[mid].to_dict()
                          for mid in self.manifest_order
                          if mid in self.manifests],
            "manifest_order": list(self.manifest_order),
            "current_manifest": dict(self.current_manifest_ids),
            "editions": [e.to_dict() for e in self.editions.values()],
            "withdrawals": [self.withdrawals[wid].to_dict()
                            for wid in self.withdrawal_order
                            if wid in self.withdrawals],
            "withdrawal_order": list(self.withdrawal_order),
            "withdrawn_keys": list(self.withdrawn.keys()),
            "terminals": [t.to_dict() for t in self.terminals.values()],
            "orders": [self.orders[no].to_dict()
                      for no in sorted(self.orders)],
        }

    def restore(self, data: Optional[dict[str, Any]]) -> None:
        if not data:
            return
        self.order_seq = int(data.get("order_seq", 0))
        self.state_versions = {k: int(v)
                               for k, v in data.get("state_versions", {}).items()}
        self.manifests = {}
        for item in data.get("manifests", []):
            mf = Manifest.from_dict(item)
            self.manifests[mf.id] = mf
        self.manifest_order = [mid for mid in data.get("manifest_order", [])
                               if mid in self.manifests]
        self.current_manifest_ids = dict(data.get("current_manifest", {}))
        self.editions = {}
        for item in data.get("editions", []):
            ed = EditionInfo.from_dict(item)
            self.editions[ed.edition_id] = ed
        self.withdrawals = {}
        for item in data.get("withdrawals", []):
            wd = Withdrawal.from_dict(item)
            self.withdrawals[wd.id] = wd
        self.withdrawal_order = [wid for wid in
                                  data.get("withdrawal_order", [])
                                  if wid in self.withdrawals]
        # 永久撤回黑名单由撤回事件重建（每份快照里两者一一对应）
        self.withdrawn = {wd.edition_key: wd
                          for wd in self.withdrawals.values()}
        self.terminals = {t["terminal_id"]: Terminal.from_dict(t)
                          for t in data.get("terminals", [])}
        self.orders = {int(o["order_no"]): Order.from_dict(o)
                       for o in data.get("orders", [])}

    def _persist_locked(self) -> None:
        self.host._persist_locked()

    # ----- 版本解析 ---------------------------------------------------------

    def _resolve_source_locked(
            self, chapter: Any, *,
            revision_id: Optional[str] = None,
            version: Any = None
    ) -> tuple[int, Optional[str], str]:
        """把「章号 + 原文版本号 / revision_id」解析为不可变原文快照。

        优先使用协作校订产生的 :class:`EditRevision`（其 ``number`` 即章内
        原文版本号、正文不可变）；章节尚未启用校订时，把当前正文视为第 1 版。
        返回 ``(source_version, revision_id, content)``。
        """
        revisions = self.host.revisions.get(chapter.id, {})
        order = self.host.revision_order.get(chapter.id, [])

        if revision_id:
            rev = revisions.get(revision_id)
            if rev is None:
                raise NotFoundError(
                    f"章节 {chapter.id} 没有原文版本 {revision_id}",
                    code="source_revision_not_found")
            return rev.number, rev.id, rev.content

        ver = _as_version(version)
        if ver is not None:
            for rid in order:
                rev = revisions.get(rid)
                if rev is not None and rev.number == ver:
                    return rev.number, rev.id, rev.content
            if not revisions and ver == 1:
                # 未启用协作校订的章节：当前正文即唯一的第 1 版
                return 1, None, chapter.content
            raise NotFoundError(
                f"章节 {chapter.id} 没有原文版本号 {ver}",
                code="source_version_not_found",
                details={"chapter_id": chapter.id, "source_version": ver,
                         "available_versions": [
                             revisions[rid].number for rid in order
                             if rid in revisions] or [1]})

        collab = self.host.collaborations.get(chapter.id)
        if collab is not None and collab.current_revision_id:
            rev = revisions.get(collab.current_revision_id)
            if rev is not None:
                return rev.number, rev.id, rev.content
        return 1, None, chapter.content

    def _ensure_edition_locked(self, chapter: Any, product_line: str,
                               source_version: int,
                               revision_id: Optional[str],
                               content: str) -> EditionInfo:
        edition_id = deterministic_edition_id(
            product_line, chapter.id, source_version)
        ed = self.editions.get(edition_id)
        if ed is None:
            ed = EditionInfo(
                edition_id=edition_id, product_line=product_line,
                chapter_id=chapter.id,
                edition_key=edition_key(chapter.id, source_version),
                source_version=source_version, revision_id=revision_id,
                title=chapter.title, content=content)
            self.editions[edition_id] = ed
        return ed

    def _effective_entries_locked(self,
                                  mf: Optional[Manifest]) -> list[ManifestEntry]:
        if mf is None:
            return []
        # 永久撤回的章版立即退出当前有效清单
        return [e for e in mf.entries if e.edition_key not in self.withdrawn]

    def _fingerprint_locked(self, terminal: Terminal) -> str:
        return f"{self.state_versions.get(terminal.product_line, 0)}:" \
               f"{terminal.confirmed_order_no}"

    # ----- 清单发布 ---------------------------------------------------------

    def publish_manifest(self, *, product_line: Any,
                         entries: Any,
                         published_by: str = "",
                         note: str = "") -> dict[str, Any]:
        if not isinstance(product_line, str) or not product_line.strip():
            raise ManualError("product_line 必须是非空字符串",
                              code="missing_field")
        product_line = product_line.strip()
        if not isinstance(entries, list):
            raise ManualError("entries 必须是清单条目数组",
                              code="invalid_manifest")
        if not entries:
            raise ManualError(
                "离线清单至少包含一个章版条目；移除章节请在新清单中省略该章"
                "或撤回对应章版",
                code="empty_manifest")

        with self.host._lock:
            built: list[ManifestEntry] = []
            seen_chapters: set[str] = set()
            for raw in entries:
                if not isinstance(raw, dict):
                    raise ManualError("每个清单条目必须是对象",
                                      code="invalid_manifest_entry")
                cid = _pick(raw, "chapter_id", "chapterId", "chapterID",
                            "chapter", "章号")
                if not isinstance(cid, str) or not cid.strip():
                    raise ManualError("清单条目缺少 chapter_id（章号）",
                                      code="missing_field")
                cid = cid.strip()
                if cid in seen_chapters:
                    raise ConflictError(
                        f"章节 {cid} 在同一份离线清单中出现了多个版本；"
                        "每章至多一版",
                        code="duplicate_chapter_in_manifest",
                        details={"chapter_id": cid})
                seen_chapters.add(cid)

                chapter = self.host.chapters.get(cid)
                if chapter is None:
                    raise NotFoundError(
                        f"章号 {cid} 不存在，无法选稿",
                        code="chapter_not_found")
                if chapter.product_line != product_line:
                    raise ConflictError(
                        f"章节 {cid} 属于产品线 {chapter.product_line!r}，"
                        f"不能选入产品线 {product_line!r} 的离线清单",
                        code="product_line_mismatch",
                        details={"chapter_id": cid,
                                 "chapter_product_line": chapter.product_line,
                                 "manifest_product_line": product_line})

                revision_ref = _pick(raw, "revision_id", "revisionId",
                                     "rev_id", "revId", "revision")
                version_ref = _pick(raw, "version", "source_version",
                                    "sourceVersion", "revision_number",
                                    "revisionNumber", "revision_no",
                                    "revisionNo", "rev_number", "revNumber",
                                    "原文版本号")
                sv, rid, content = self._resolve_source_locked(
                    chapter, revision_id=revision_ref, version=version_ref)
                key = edition_key(cid, sv)
                wd = self.withdrawn.get(key)
                if isinstance(wd, Withdrawal):
                    raise ConflictError(
                        f"章版 {cid} 第 {sv} 版已被永久撤回，不能再发布",
                        code="edition_withdrawn", http_status=409,
                        details={"chapter_id": cid, "source_version": sv,
                                 "edition_key": key,
                                 "withdrawal_id": wd.id,
                                 "withdrawn_at": wd.withdrawn_at,
                                 "reason": wd.reason})

                ed = self._ensure_edition_locked(
                    chapter, product_line, sv, rid, content)
                built.append(ManifestEntry(
                    chapter_id=cid, chapter_title=chapter.title,
                    edition_id=ed.edition_id, edition_key=key,
                    source_version=sv, revision_id=rid, content=content))

            mf_version = sum(1 for m in self.manifests.values()
                             if m.product_line == product_line) + 1
            mf = Manifest(id=_new_id("mf"), product_line=product_line,
                          version=mf_version, published_at=_now(),
                          entries=built, published_by=published_by or "",
                          note=note or "")
            self.manifests[mf.id] = mf
            self.manifest_order.append(mf.id)
            self.current_manifest_ids[product_line] = mf.id
            self.state_versions[product_line] = \
                self.state_versions.get(product_line, 0) + 1
            self._persist_locked()
            return self.manifest_dict(mf)

    def manifest_dict(self, mf: Manifest, *,
                      effective_only: bool = False) -> dict[str, Any]:
        entries = mf.entries
        if effective_only:
            entries = self._effective_entries_locked(mf)
        return {
            **mf.to_dict(),
            "entries": [e.to_dict() for e in entries],
            "entry_count": len(entries),
            "state_version": self.state_versions.get(mf.product_line, 0),
            "withdrawn_entry_keys": [
                e.edition_key for e in mf.entries
                if isinstance(self.withdrawn.get(e.edition_key), Withdrawal)],
        }

    def list_manifests(self, product_line: Optional[str] = None
                       ) -> dict[str, Any]:
        with self.host._lock:
            items = [self.manifest_dict(self.manifests[mid])
                     for mid in self.manifest_order
                     if mid in self.manifests
                     and (product_line is None
                          or self.manifests[mid].product_line == product_line)]
            return {"manifests": items, "count": len(items)}

    def get_manifest(self, manifest_id: str) -> dict[str, Any]:
        with self.host._lock:
            mf = self.manifests.get(manifest_id)
            if mf is None:
                raise NotFoundError(f"离线清单 {manifest_id} 不存在",
                                    code="manifest_not_found")
            return self.manifest_dict(mf)

    def current_manifest(self, product_line: str) -> dict[str, Any]:
        with self.host._lock:
            mf_id = self.current_manifest_ids.get(product_line)
            mf = self.manifests.get(mf_id or "")
            if mf is None:
                raise NotFoundError(
                    f"产品线 {product_line!r} 还没有发布过离线清单",
                    code="manifest_not_found")
            return self.manifest_dict(mf, effective_only=True)

    def package(self, product_line: str) -> dict[str, Any]:
        """离线分发包：当前有效清单 + 每版正文（撤回版已剔除）。"""
        data = self.current_manifest(product_line)
        data["package_format"] = "manual-offline-package/v1"
        data["product_line"] = product_line
        return data

    # ----- 章版撤回 ---------------------------------------------------------

    def withdraw_edition(self, *, product_line: Any = None,
                         chapter_id: Any = None,
                         version: Any = None,
                         revision_id: Any = None,
                         edition_id: Any = None,
                         reason: str = "",
                         withdrawn_by: str = "") -> dict[str, Any]:
        """永久撤回一个章版；立即移出当前清单并生成可查询的影响报告。

        重复撤回同一章版幂等返回同一份撤回报告。
        """
        with self.host._lock:
            ed: Optional[EditionInfo] = None
            if edition_id:
                ed = self.editions.get(str(edition_id))
                if ed is None:
                    raise NotFoundError(
                        f"章版档案 {edition_id} 不存在",
                        code="edition_not_found")
            else:
                cid = _pick({"chapter_id": chapter_id}, "chapter_id")
                if not isinstance(cid, str) or not cid.strip():
                    raise ManualError("撤回需要 chapter_id（章号）",
                                      code="missing_field")
                cid = cid.strip()
                chapter = self.host.chapters.get(cid)
                if chapter is None:
                    raise NotFoundError(f"章号 {cid} 不存在",
                                        code="chapter_not_found")
                line = product_line or chapter.product_line
                if not isinstance(line, str) or not line.strip():
                    raise ManualError("撤回需要 product_line",
                                      code="missing_field")
                line = line.strip()
                if product_line and chapter.product_line != line:
                    raise ConflictError(
                        f"章节 {cid} 属于产品线 {chapter.product_line!r}，"
                        f"与指定产品线 {line!r} 不一致",
                        code="product_line_mismatch")
                sv, rid, content = self._resolve_source_locked(
                    chapter, revision_id=revision_id, version=version)
                ed = self._ensure_edition_locked(
                    chapter, line, sv, rid, content)

            key = ed.edition_key
            existing = self.withdrawn.get(key)
            if isinstance(existing, Withdrawal):
                return self.withdrawal_report(existing.id)

            wd = Withdrawal(
                id=_new_id("wd"), edition_key=key, edition_id=ed.edition_id,
                product_line=ed.product_line, chapter_id=ed.chapter_id,
                source_version=ed.source_version, revision_id=ed.revision_id,
                edition={**ed.to_dict(), "withdrawn": True},
                reason=reason or "错版手册永久撤回",
                withdrawn_by=withdrawn_by or "",
                withdrawn_at=_now(),
                order_seq_at_withdrawal=self.order_seq)
            self.withdrawn[key] = wd
            self.withdrawals[wd.id] = wd
            self.withdrawal_order.append(wd.id)
            self.state_versions[ed.product_line] = \
                self.state_versions.get(ed.product_line, 0) + 1
            self._persist_locked()
            return self.withdrawal_report(wd.id)

    def list_withdrawals(self) -> dict[str, Any]:
        with self.host._lock:
            return {
                "withdrawals": [self.withdrawals[wid].to_dict()
                                for wid in self.withdrawal_order
                                if wid in self.withdrawals],
                "count": len(self.withdrawal_order),
            }

    def get_edition_content(self, edition_id: str) -> dict[str, Any]:
        with self.host._lock:
            ed = self.editions.get(edition_id)
            if ed is None:
                raise NotFoundError(f"章版 {edition_id} 不存在",
                                    code="edition_not_found")
            if isinstance(self.withdrawn.get(ed.edition_key), Withdrawal):
                wd = self.withdrawn[ed.edition_key]
                raise ManualError(
                    f"章版 {ed.chapter_id} 第 {ed.source_version} 版已永久撤回，"
                    "离线分发接口不再提供其正文",
                    code="edition_withdrawn", http_status=410,
                    details={"edition_id": ed.edition_id,
                              "edition_key": ed.edition_key,
                              "withdrawal_id": wd.id,
                              "withdrawn_at": wd.withdrawn_at,
                              "reason": wd.reason})
            return {"status": "available", **ed.to_dict()}

    def get_edition_content_by_ref(self, product_line: str,
                                  chapter_id: str,
                                  version: Any) -> dict[str, Any]:
        with self.host._lock:
            chapter = self.host.chapters.get(chapter_id)
            if chapter is None:
                raise NotFoundError(f"章号 {chapter_id} 不存在",
                                    code="chapter_not_found")
            if chapter.product_line != product_line:
                raise ConflictError(
                    f"章节 {chapter_id} 不属于产品线 {product_line!r}",
                    code="product_line_mismatch")
            sv, rid, content = self._resolve_source_locked(
                chapter, version=version)
            ed = self._ensure_edition_locked(
                chapter, product_line, sv, rid, content)
            return self.get_edition_content(ed.edition_id)

    # ----- 终端登记 ---------------------------------------------------------

    def register_terminal(self, *, terminal_id: Any,
                          product_line: Any,
                          name: str = "") -> dict[str, Any]:
        if not isinstance(terminal_id, str) or not terminal_id.strip():
            raise ManualError("terminal_id 必须是非空字符串",
                              code="missing_field")
        terminal_id = terminal_id.strip()
        if not isinstance(product_line, str) or not product_line.strip():
            raise ManualError("product_line 必须是非空字符串",
                              code="missing_field")
        product_line = product_line.strip()
        with self.host._lock:
            existing = self.terminals.get(terminal_id)
            if existing is not None:
                if existing.product_line != product_line:
                    raise ConflictError(
                        f"终端 {terminal_id} 已登记到产品线 "
                        f"{existing.product_line!r}，不能改登记到 "
                        f"{product_line!r}",
                        code="terminal_line_mismatch",
                        details={"terminal_id": terminal_id,
                                 "registered_product_line":
                                     existing.product_line,
                                 "requested_product_line": product_line})
                return {**existing.to_dict(), "already_registered": True}
            terminal = Terminal(terminal_id=terminal_id,
                                 product_line=product_line, name=name or "")
            self.terminals[terminal_id] = terminal
            self._persist_locked()
            return {**terminal.to_dict(), "already_registered": False}

    def list_terminals(self, product_line: Optional[str] = None
                       ) -> dict[str, Any]:
        with self.host._lock:
            items = [t.to_dict() for t in self.terminals.values()
                     if product_line is None
                     or t.product_line == product_line]
            return {"terminals": items, "count": len(items)}

    def get_terminal(self, terminal_id: str) -> dict[str, Any]:
        with self.host._lock:
            t = self.terminals.get(terminal_id)
            if t is None:
                raise NotFoundError(f"终端 {terminal_id} 未登记",
                                    code="terminal_not_found")
            return {
                **t.to_dict(),
                "orders": [self._order_dict(self.orders[no])
                           for no in t.order_nos if no in self.orders],
            }

    # ----- 可能状态可达性分析（撤回判定与正文省略共用） ----------------------

    @staticmethod
    def _apply_slot_action(value: Optional[str],
                           action: tuple[str, Optional[str]]
                           ) -> Optional[str]:
        kind, target = action
        if kind == "install":
            return target
        return None  # delete

    def _chapter_possible_values_locked(
            self, terminal: Terminal, chapter_id: str
    ) -> set[Optional[str]]:
        """终端在「所有与已收回执一致的合法应用历史」中，某章当前可能的
        章版集合（``None`` 表示该章不存在）。

        终端规则：单按单号递增应用、可跳过中间单；回执中的单视为已强制应用。
        逐单做集合 DP：未回执的单可应用可跳过，已回执的单只能应用。
        """
        possible: set[Optional[str]] = {None}
        for no in terminal.order_nos:  # 已按签发顺序 append，单号递增
            order = self.orders.get(no)
            if order is None:
                continue
            action: Optional[tuple[str, Optional[str]]] = None
            for inst in order.installs:
                if inst.chapter_id == chapter_id:
                    action = ("install", inst.edition_key)
                    break
            if action is None and chapter_id in order.deletes:
                action = ("delete", None)
            if action is None:
                continue
            applied = {self._apply_slot_action(v, action) for v in possible}
            if no in terminal.receipts:
                possible = applied  # 回执 -> 该单必然已应用
            else:
                possible = possible | applied
        return possible

    def _touched_chapters_locked(self, terminal: Terminal) -> set[str]:
        touched: set[str] = set()
        for no in terminal.order_nos:
            order = self.orders.get(no)
            if order is None:
                continue
            touched.update(i.chapter_id for i in order.installs)
            touched.update(order.deletes)
        return touched

    # ----- 领单 -------------------------------------------------------------

    def pull_order(self, *, terminal_id: Any, request_id: Any,
                   **_extra: Any) -> dict[str, Any]:
        if not isinstance(terminal_id, str) or not terminal_id.strip():
            raise ManualError("terminal_id 必须是非空字符串",
                              code="missing_field")
        terminal_id = terminal_id.strip()
        if not isinstance(request_id, str) or not request_id.strip():
            raise ManualError("每次领单必须提供非空 request_id（请求号）",
                              code="missing_field")
        request_id = request_id.strip()

        with self.host._lock:
            terminal = self.terminals.get(terminal_id)
            if terminal is None:
                raise NotFoundError(
                    f"终端 {terminal_id} 未登记，请先登记到一条产品线",
                    code="terminal_not_found")

            fingerprint = self._fingerprint_locked(terminal)
            record = terminal.requests.get(request_id)
            if record is not None:
                if record.fingerprint == fingerprint \
                        and record.order_no in self.orders:
                    # 清单与最新确认都未变：同请求号重领必须返回原单
                    return self._order_dict(self.orders[record.order_no],
                                            replayed=True)
                raise ManualError(
                    "请求号已过期：离线清单或终端最新安装确认已变化，"
                    "请用新的请求号领单",
                    code="request_expired", http_status=409,
                    details={"expired": True, "status": "expired",
                             "request_id": request_id,
                             "terminal_id": terminal_id,
                             "issued_order_no": record.order_no,
                             "issued_fingerprint": record.fingerprint,
                             "current_fingerprint": fingerprint,
                             "state_version":
                                 self.state_versions.get(
                                     terminal.product_line, 0),
                             "confirmed_order_no":
                                 terminal.confirmed_order_no})

            # 新请求号 -> 全局单号序列 +1（全局唯一，对该终端自然递增）
            self.order_seq += 1
            order_no = self.order_seq

            mf_id = self.current_manifest_ids.get(terminal.product_line)
            mf = self.manifests.get(mf_id or "")
            effective = self._effective_entries_locked(mf)

            installs: list[OrderInstall] = []
            target_chapters: set[str] = set()
            for entry in effective:
                target_chapters.add(entry.chapter_id)
                possible = self._chapter_possible_values_locked(
                    terminal, entry.chapter_id)
                if possible == {entry.edition_key}:
                    # 所有可能安装状态里都已是目标版：不重发正文
                    install = OrderInstall(
                        chapter_id=entry.chapter_id,
                        chapter_title=entry.chapter_title,
                        edition_id=entry.edition_id,
                        edition_key=entry.edition_key,
                        source_version=entry.source_version,
                        revision_id=entry.revision_id,
                        content=None, content_omitted=True)
                else:
                    install = OrderInstall(
                        chapter_id=entry.chapter_id,
                        chapter_title=entry.chapter_title,
                        edition_id=entry.edition_id,
                        edition_key=entry.edition_key,
                        source_version=entry.source_version,
                        revision_id=entry.revision_id,
                        content=entry.content, content_omitted=False)
                installs.append(install)

            # 已移出清单、但在任一可能状态中仍存在的章 -> 明确删除
            deletes: list[str] = []
            for cid in sorted(self._touched_chapters_locked(terminal)
                              - target_chapters):
                possible = self._chapter_possible_values_locked(terminal, cid)
                if possible != {None}:
                    deletes.append(cid)

            order = Order(
                order_no=order_no, order_id=f"ord-{order_no}",
                terminal_id=terminal_id, request_id=request_id,
                issued_at=_now(),
                state_version=self.state_versions.get(
                    terminal.product_line, 0),
                product_line=terminal.product_line,
                manifest_id=mf.id if mf is not None else None,
                fingerprint=fingerprint,
                installs=installs, deletes=deletes)
            self.orders[order_no] = order
            terminal.order_nos.append(order_no)
            terminal.requests[request_id] = RequestRecord(
                request_id=request_id, order_no=order_no,
                fingerprint=fingerprint)
            self._persist_locked()
            return self._order_dict(order, replayed=False)

    def _order_dict(self, order: Order, *, replayed: bool = False) -> dict[str, Any]:
        data = order.to_dict()
        data["replayed"] = replayed
        data["install_count"] = len(order.installs)
        data["delete_count"] = len(order.deletes)
        data["protocol"] = "manual-offline-order/v1"
        # 常见命名别名（同一载荷，便于不同终端实现消费）
        data["delete_chapters"] = list(order.deletes)
        data["deleteChapters"] = list(order.deletes)
        data["items"] = [i.to_dict() for i in order.installs]
        data["order_number"] = order.order_no
        return data

    # ----- 安装回执 ---------------------------------------------------------

    def submit_receipt(self, *, terminal_id: Any, order_no: Any,
                       status: str = "installed",
                       installed: Optional[list[Any]] = None,
                       deleted: Optional[list[Any]] = None,
                       note: str = "",
                       **_extra: Any) -> dict[str, Any]:
        if not isinstance(terminal_id, str) or not terminal_id.strip():
            raise ManualError("terminal_id 必须是非空字符串",
                              code="missing_field")
        terminal_id = terminal_id.strip()
        try:
            no = int(order_no)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            raise ManualError(f"order_no 必须是整数单号，收到 {order_no!r}",
                              code="invalid_order_no")
        if no <= 0:
            raise ManualError("order_no 必须是正整数",
                              code="invalid_order_no")

        with self.host._lock:
            terminal = self.terminals.get(terminal_id)
            if terminal is None:
                raise NotFoundError(f"终端 {terminal_id} 未登记",
                                    code="terminal_not_found")
            order = self.orders.get(no)
            if order is None:
                raise NotFoundError(f"单号 {no} 不存在",
                                    code="order_not_found")
            if order.terminal_id != terminal_id:
                # 别的终端拿到的单号不能代为确认
                raise ManualError(
                    f"单号 {no} 属于终端 {order.terminal_id!r}，"
                    f"终端 {terminal_id!r} 不能提交该单回执",
                    code="order_terminal_mismatch", http_status=403,
                    details={"order_no": no,
                             "order_terminal_id": order.terminal_id,
                             "requested_terminal_id": terminal_id})

            existing = terminal.receipts.get(no)
            if existing is not None:
                # 重复回执幂等：不改变确认进度
                return {**existing.to_dict(), "accepted": True,
                        "duplicate": True,
                        "terminal_id": terminal_id,
                        "confirmed_order_no": terminal.confirmed_order_no}

            receipt = Receipt(
                order_no=no, received_at=_now(),
                status=status or "installed",
                reported_installed=[x for x in (installed or [])
                                    if isinstance(x, dict)],
                reported_deleted=[str(x) for x in (deleted or [])],
                note=note or "")
            terminal.receipts[no] = receipt
            # 乱序回执：进度只增不减
            if no > terminal.confirmed_order_no:
                terminal.confirmed_order_no = no
            self._persist_locked()
            return {**receipt.to_dict(), "accepted": True,
                    "duplicate": False, "terminal_id": terminal_id,
                    "confirmed_order_no": terminal.confirmed_order_no}

    # ----- 撤回影响报告 -----------------------------------------------------

    def withdrawal_report(self, withdrawal_id: str,
                          status_filter: Optional[str] = None
                          ) -> dict[str, Any]:
        with self.host._lock:
            wd = self.withdrawals.get(withdrawal_id)
            if wd is None:
                raise NotFoundError(
                    f"撤回事件 {withdrawal_id} 不存在",
                    code="withdrawal_not_found")

            rows: list[dict[str, Any]] = []
            for terminal in self.terminals.values():
                if terminal.product_line != wd.product_line:
                    continue
                exposure = [no for no in terminal.order_nos
                            if (o := self.orders.get(no)) is not None
                            and any(i.edition_key == wd.edition_key
                                    for i in o.installs)]
                if not exposure:
                    continue  # 从未领到过涉及该错版的单 -> 不受本次撤回影响

                possible = self._chapter_possible_values_locked(
                    terminal, wd.chapter_id)
                still_possible = wd.edition_key in possible
                status = STATUS_PENDING if still_possible else STATUS_CLEARED

                clear_evidence: list[int] = []
                for no in terminal.receipts:
                    order = self.orders.get(no)
                    if order is None:
                        continue
                    touches = any(i.chapter_id == wd.chapter_id
                                  for i in order.installs) \
                        or wd.chapter_id in order.deletes
                    if touches:
                        action_values: set[Optional[str]] = {None}
                        # 仅评估该回执单对本章的动作结果（它被强制应用）
                        action = None
                        for inst in order.installs:
                            if inst.chapter_id == wd.chapter_id:
                                action = ("install", inst.edition_key)
                                break
                        if action is None and wd.chapter_id in order.deletes:
                            action = ("delete", None)
                        if action is not None and \
                                self._apply_slot_action(None, action) \
                                != wd.edition_key:
                            clear_evidence.append(no)

                row = {
                    "terminal_id": terminal.terminal_id,
                    "product_line": terminal.product_line,
                    "status": status,
                    "state": status,
                    "clearance_state": status,
                    "status_zh": STATUS_ZH[status],
                    "label": STATUS_ZH[status],
                    "cleared": status == STATUS_CLEARED,
                    "pending_clear": status == STATUS_PENDING,
                    "confirmed_order_no": terminal.confirmed_order_no,
                    "latest_order_no": terminal.order_nos[-1]
                        if terminal.order_nos else 0,
                    "exposure_order_nos": exposure,
                    "receipt_order_nos": sorted(terminal.receipts.keys()),
                    "clear_evidence_order_nos": sorted(set(clear_evidence)),
                    "possible_chapter_states": sorted(
                        ("<absent>" if v is None else v) for v in possible),
                }
                if status_filter and status != status_filter \
                        and status_filter not in (STATUS_ZH[status],):
                    continue
                rows.append(row)

            # 待清除在前，便于值班人员优先处理
            rows.sort(key=lambda r: (0 if r["status"] == STATUS_PENDING else 1,
                                     r["terminal_id"]))
            pending = sum(1 for r in rows if r["status"] == STATUS_PENDING)
            cleared = sum(1 for r in rows if r["status"] == STATUS_CLEARED)
            return {
                **wd.to_dict(),
                "summary": {
                    "affected_terminals": len(rows),
                    STATUS_PENDING: pending,
                    "pending_clear": pending,
                    STATUS_CLEARED: cleared,
                    "cleared": cleared,
                },
                "terminals": rows,
            }

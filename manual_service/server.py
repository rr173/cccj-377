"""纯标准库 HTTP 服务，把 :mod:`manual_service.store` 的领域能力暴露为 JSON API。"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlparse

from .store import (
    ManualError,
    NotFoundError,
    Store,
)


class ManualHTTPRequestHandler(BaseHTTPRequestHandler):
    store: Store  # 由 build_server 注入到类属性

    server_version = "ManualSplitHTTP/1.0"

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            body = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ManualError(f"请求体不是合法 JSON：{exc}",
                              code="invalid_json")
        if not isinstance(body, dict):
            raise ManualError("请求体必须是 JSON 对象", code="invalid_json")
        return body

    def _send_json(self, status: int, payload: Any) -> None:
        data = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _send_error(self, exc: ManualError) -> None:
        self._send_json(exc.http_status, exc.to_dict())

    def log_message(self, fmt: str, *args: Any) -> None:  # 安静一点
        return

    # ------------------------------------------------------------------
    # 路由
    # ------------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802 (stdlib 命名)
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        path = urlparse(self.path).path.rstrip("/") or "/"
        routes = ROUTES.get(method, {})
        try:
            for pattern, handler in routes.items():
                params = _match(pattern, path)
                if params is not None:
                    handler(self, **params)
                    return
            self._send_json(404, {
                "error": "route_not_found",
                "message": f"没有 {method} {path} 这条路由",
            })
        except ManualError as exc:
            self._send_error(exc)
        except Exception as exc:  # pragma: no cover - 兜底
            self._send_json(500, {
                "error": "internal_error",
                "message": str(exc),
            })

    # ------------------------------------------------------------------
    # 端点实现
    # ------------------------------------------------------------------

    # 健康检查
    def handle_health(self) -> None:
        self._send_json(200, {"status": "ok", "service": "manual-split"})

    # 章节
    def handle_create_chapter(self) -> None:
        body = self._read_json()
        result = self.store.create_chapter(
            chapter_id=_require(body, "chapter_id"),
            title=_require(body, "title"),
            product_line=_require(body, "product_line"),
            content=_require(body, "content"),
        )
        self._send_json(201, result)

    def handle_get_chapter(self, chapter_id: str) -> None:
        self._send_json(200, self.store.get_chapter(chapter_id).to_dict())

    def handle_retire_chapter(self, chapter_id: str) -> None:
        self._send_json(200, self.store.retire_chapter(chapter_id))

    # 旧稿件
    def handle_create_manuscript(self) -> None:
        body = self._read_json()
        result = self.store.create_manuscript(
            legacy_id=_require(body, "legacy_id"),
            title=_require(body, "title"),
            content=_require(body, "content"),
        )
        self._send_json(201, result)

    def handle_delete_manuscript(self, legacy_id: str) -> None:
        self._send_json(200, self.store.delete_manuscript(legacy_id))

    def handle_revoke_manuscript(self, legacy_id: str) -> None:
        body = self._read_json()
        self._send_json(200, self.store.revoke_manuscript(
            legacy_id, reason=body.get("reason", "")))

    # 拆分
    def handle_register_split(self) -> None:
        body = self._read_json()
        result = self.store.register_split(
            legacy_id=_require(body, "legacy_id"),
            candidate_chapter_ids=_require(body, "candidate_chapter_ids"),
        )
        self._send_json(200, result)

    # 别名
    def handle_propose_alias(self) -> None:
        body = self._read_json()
        result = self.store.propose_alias(
            alias_name=_require(body, "alias_name"),
            target=_require(body, "target"),
            kind=_require(body, "kind"),
            note=body.get("note", ""),
        )
        self._send_json(201, result)

    def handle_approve_alias(self, alias_name: str) -> None:
        self._send_json(200, self.store.approve_alias(alias_name))

    def handle_list_aliases(self) -> None:
        self._send_json(200, {"aliases": self.store.list_aliases()})

    def handle_alias_group(self) -> None:
        body = self._read_json()
        result = self.store.apply_alias_group(
            _require(body, "entries"))
        self._send_json(200, result)

    # 公开解析
    def handle_resolve_legacy(self, legacy_id: str) -> None:
        self._send_json(200, self.store.resolve_legacy(legacy_id))

    # 外部引用
    def handle_register_reference(self) -> None:
        body = self._read_json()
        result = self.store.register_reference(
            mode=_require(body, "mode"),
            chapter_id=body.get("chapter_id"),
            legacy_id=body.get("legacy_id"),
        )
        self._send_json(201, result)

    def handle_resolve_reference(self, ref_id: str) -> None:
        self._send_json(200, self.store.resolve_reference(ref_id))

    def handle_revoke_reference(self, ref_id: str) -> None:
        body = self._read_json()
        self._send_json(200, self.store.revoke_reference(
            ref_id, reason=body.get("reason", "")))


    # ------------------------------------------------------------------
    # 协作校订
    # ------------------------------------------------------------------

    def handle_enable_collaboration(self, chapter_id: str) -> None:
        body = self._read_json()
        result = self.store.enable_collaboration(
            chapter_id, enabled_by=body.get("enabled_by", ""))
        self._send_json(200, result)

    def handle_get_collaboration(self, chapter_id: str) -> None:
        self._send_json(200, self.store.get_collaboration(chapter_id))

    def handle_list_revisions(self, chapter_id: str) -> None:
        self._send_json(200, self.store.list_revisions(chapter_id))

    def handle_get_revision(self, chapter_id: str,
                            revision_id: str) -> None:
        self._send_json(200,
                        self.store.get_revision(chapter_id, revision_id))

    def handle_submit_edit(self, chapter_id: str) -> None:
        body = self._read_json()
        result = self.store.submit_edit(
            chapter_id,
            base_revision=_require(body, "base_revision"),
            ops=_require(body, "ops"),
            author=body.get("author", ""),
        )
        self._send_json(201, result)

    def handle_submit_translation(self, chapter_id: str) -> None:
        body = self._read_json()
        result = self.store.submit_translation(
            chapter_id,
            language=_require(body, "language"),
            text=_require(body, "text"),
            start=_int_field(body, "start"),
            end=_int_field(body, "end"),
            revision_id=body.get("revision_id"),
            translator=body.get("translator", ""),
        )
        self._send_json(201, result)

    def handle_list_translations(self, chapter_id: str) -> None:
        query = parse_qs(urlparse(self.path).query)
        language = (query.get("language") or [None])[0]
        status = (query.get("status") or [None])[0]
        self._send_json(200, self.store.list_translations(
            chapter_id, language=language, status=status))

    def handle_get_translation(self, chapter_id: str,
                               translation_id: str) -> None:
        self._send_json(200, self.store.get_translation(
            chapter_id, translation_id))

    def handle_approve_translation(self, chapter_id: str,
                                   translation_id: str) -> None:
        body = self._read_json()
        result = self.store.approve_translation(
            chapter_id, translation_id,
            reviewer=body.get("reviewer", ""),
            supersedes=body.get("supersedes"))
        self._send_json(200, result)

    def handle_reject_translation(self, chapter_id: str,
                                  translation_id: str) -> None:
        body = self._read_json()
        result = self.store.reject_translation(
            chapter_id, translation_id,
            reviewer=body.get("reviewer", ""),
            reason=body.get("reason", ""))
        self._send_json(200, result)

    def handle_read_chapter(self, chapter_id: str) -> None:
        query = parse_qs(urlparse(self.path).query)
        language = (query.get("language") or [None])[0]
        self._send_json(200, self.store.read_chapter(
            chapter_id, language=language))

    # ------------------------------------------------------------------
    # 离线清单发布 / 章版撤回 / 终端领单回执
    # ------------------------------------------------------------------

    def handle_offline_publish(self) -> None:
        body = self._read_json()
        result = self.store.offline.publish_manifest(
            product_line=_pick_field(body, "product_line", "productLine",
                                     "line"),
            entries=_pick_field(body, "entries", "items", "chapters",
                                "selections", "清单") or [],
            published_by=_pick_field(body, "published_by", "publisher",
                                     "published_by_name", "by") or "",
            note=_pick_field(body, "note", "remark") or "",
        )
        self._send_json(201, result)

    def handle_offline_list_manifests(self) -> None:
        query = parse_qs(urlparse(self.path).query)
        product_line = (query.get("product_line") or query.get("line")
                        or [None])[0]
        self._send_json(200,
                        self.store.offline.list_manifests(product_line))

    def handle_offline_get_manifest(self, manifest_id: str) -> None:
        self._send_json(200, self.store.offline.get_manifest(manifest_id))

    def handle_offline_current_manifest(self, product_line: str) -> None:
        self._send_json(
            200, self.store.offline.current_manifest(product_line))

    def handle_offline_package(self, product_line: str) -> None:
        self._send_json(200, self.store.offline.package(product_line))

    def handle_offline_withdraw(self) -> None:
        body = self._read_json()
        result = self.store.offline.withdraw_edition(
            product_line=_pick_field(body, "product_line", "productLine",
                                     "line"),
            chapter_id=_pick_field(body, "chapter_id", "chapterId",
                                   "chapter", "章号"),
            version=_pick_field(body, "version", "source_version",
                                "sourceVersion", "revision_number",
                                "revisionNumber", "revision_no",
                                "revisionNo"),
            revision_id=_pick_field(body, "revision_id", "revisionId",
                                    "rev_id", "revId", "revision"),
            edition_id=_pick_field(body, "edition_id", "editionId",
                                   "edition"),
            reason=_pick_field(body, "reason", "revoke_reason",
                               "recall_reason") or "",
            withdrawn_by=_pick_field(body, "withdrawn_by", "withdrawnBy",
                                     "operator", "by") or "",
        )
        self._send_json(200, result)

    def handle_offline_edition_withdraw(self, edition_id: str) -> None:
        body = self._read_json()
        result = self.store.offline.withdraw_edition(
            edition_id=edition_id,
            reason=_pick_field(body, "reason", "revoke_reason") or "",
            withdrawn_by=_pick_field(body, "withdrawn_by", "operator",
                                     "by") or "")
        self._send_json(200, result)

    def handle_offline_list_withdrawals(self) -> None:
        self._send_json(200, self.store.offline.list_withdrawals())

    def handle_offline_get_withdrawal(self, withdrawal_id: str) -> None:
        query = parse_qs(urlparse(self.path).query)
        status_filter = (query.get("status") or [None])[0]
        self._send_json(200, self.store.offline.withdrawal_report(
            withdrawal_id, status_filter=status_filter))

    def handle_offline_edition_content(self, edition_id: str) -> None:
        self._send_json(
            200, self.store.offline.get_edition_content(edition_id))

    def handle_offline_distribution_content(self, product_line: str,
                                           chapter_id: str,
                                           version: str) -> None:
        self._send_json(200, self.store.offline.get_edition_content_by_ref(
            product_line, chapter_id, version))

    def handle_terminal_register(self) -> None:
        body = self._read_json()
        result = self.store.offline.register_terminal(
            terminal_id=_pick_field(body, "terminal_id", "terminalId", "id",
                                    "终端编号"),
            product_line=_pick_field(body, "product_line", "productLine",
                                     "line"),
            name=_pick_field(body, "name", "terminal_name", "label") or "",
        )
        self._send_json(201 if not result.get("already_registered")
                        else 200, result)

    def handle_terminal_list(self) -> None:
        query = parse_qs(urlparse(self.path).query)
        product_line = (query.get("product_line") or query.get("line")
                        or [None])[0]
        self._send_json(200,
                        self.store.offline.list_terminals(product_line))

    def handle_terminal_get(self, terminal_id: str) -> None:
        self._send_json(200, self.store.offline.get_terminal(terminal_id))

    def handle_terminal_pull_post(self, terminal_id: str) -> None:
        body = self._read_json()
        request_id = _pick_field(body, "request_id", "requestId",
                                 "request_no", "requestNo",
                                 "request_number", "requestNumber",
                                 "req_id", "reqId", "nonce", "请求号")
        self._send_json(200, self.store.offline.pull_order(
            terminal_id=terminal_id, request_id=request_id))

    def handle_terminal_pull_get(self, terminal_id: str) -> None:
        query = parse_qs(urlparse(self.path).query)
        request_id = (query.get("request_id") or query.get("request_no")
                      or query.get("request_number") or query.get("req_id")
                      or [None])[0]
        self._send_json(200, self.store.offline.pull_order(
            terminal_id=terminal_id, request_id=request_id))

    def handle_terminal_receipt(self, terminal_id: str) -> None:
        body = self._read_json()
        self._send_json(200, self._build_receipt(terminal_id, body))

    def handle_order_receipt(self, order_no: str) -> None:
        body = self._read_json()
        terminal_id = _pick_field(body, "terminal_id", "terminalId",
                                  "terminal")
        self._send_json(200, self._build_receipt(
            terminal_id, body, order_no=order_no))

    def handle_receipt_global(self) -> None:
        body = self._read_json()
        terminal_id = _pick_field(body, "terminal_id", "terminalId",
                                  "terminal")
        order_no = _pick_field(body, "order_no", "order_number",
                               "order_seq", "order")
        self._send_json(200, self._build_receipt(
            terminal_id, body, order_no=order_no))

    def handle_offline_pull_body(self) -> None:
        """``POST /offline/pull`` 一类入口：终端编号也放在请求体里。"""
        body = self._read_json()
        terminal_id = _pick_field(body, "terminal_id", "terminalId",
                                  "terminal", "终端编号")
        request_id = _pick_field(body, "request_id", "requestId",
                                 "request_no", "requestNo",
                                 "request_number", "requestNumber",
                                 "req_id", "nonce", "请求号")
        self._send_json(200, self.store.offline.pull_order(
            terminal_id=terminal_id, request_id=request_id))

    # ------------------------------------------------------------------
    # 检修工单 / 设备占用周期
    # ------------------------------------------------------------------

    def handle_work_order_create(self) -> None:
        body = self._read_json()
        result = self.store.works.create_work_order(
            chapter_id=_pick_field(body, "chapter_id", "chapterId", "chapter"),
            revision_id=_pick_field(body, "revision_id", "revisionId",
                                    "rev_id", "revId", "revision"),
            version=_pick_field(body, "version", "source_version",
                                "sourceVersion", "revision_number",
                                "revisionNumber", "revision_no"),
            conditions=_pick_field(body, "conditions", "equipment_conditions",
                                   "equipmentConditions"),
            steps=_pick_field(body, "steps", "tasks", "procedure"),
            created_by=_pick_field(body, "created_by", "createdBy",
                                   "operator", "by") or "",
            work_order_id=_pick_field(body, "work_order_id", "workOrderId",
                                      "id"),
        )
        self._send_json(201, result)

    def handle_work_order_list(self) -> None:
        query = parse_qs(urlparse(self.path).query)
        status = (query.get("status") or [None])[0]
        self._send_json(200, self.store.works.list_work_orders(status))

    def handle_work_order_get(self, work_order_id: str) -> None:
        self._send_json(200,
                        self.store.works.get_work_order(work_order_id))

    def handle_work_order_sign(self, work_order_id: str,
                               step_id: Optional[str] = None) -> None:
        body = self._read_json()
        if step_id is None:
            step_id = _pick_field(body, "step_id", "stepId", "step")
            if isinstance(step_id, str):
                step_id = step_id.strip()
        else:
            body.setdefault("step_id", step_id)
        if not isinstance(step_id, str) or not step_id.strip():
            raise ManualError("签核需要 step_id", code="missing_field")
        self._send_json(200, self.store.works.sign_step(
            work_order_id, step_id.strip(),
            signer=_pick_field(body, "signer", "signed_by", "signedBy",
                               "by", "operator") or ""))

    def handle_work_order_stop(self, work_order_id: str) -> None:
        body = self._read_json()
        self._send_json(200, self.store.works.stop_work_order(
            work_order_id,
            reason=_pick_field(body, "reason", "stop_reason") or "",
            stopped_by=_pick_field(body, "stopped_by", "stoppedBy",
                                   "operator", "by") or ""))

    def handle_equipment_register(self) -> None:
        body = self._read_json()
        equipment_id = _pick_field(body, "equipment_id", "equipmentId",
                                   "id", "设备编号")
        if not isinstance(equipment_id, str) or not equipment_id.strip():
            raise ManualError("需要 equipment_id", code="missing_field")
        result = self.store.works.register_equipment(
            equipment_id, name=_pick_field(body, "name", "label") or "")
        self._send_json(200 if result.get("already_registered") else 201,
                        result)

    def handle_equipment_list(self) -> None:
        self._send_json(200, self.store.works.list_equipment())

    def handle_equipment_get(self, equipment_id: str) -> None:
        self._send_json(200, self.store.works.get_equipment(equipment_id))

    def handle_cycle_get(self, cycle_id: str) -> None:
        self._send_json(200, self.store.works.get_cycle(cycle_id))

    def handle_cycle_ready(self, equipment_id: str) -> None:
        body = self._read_json()
        self._send_json(200, self.store.works.mark_cycle_ready(
            equipment_id,
            cycle_id=_pick_field(body, "cycle_id", "cycleId"),
            confirmed_by=_pick_field(body, "confirmed_by", "confirmedBy",
                                     "operator", "by") or ""))

    def handle_cycle_ready_by_cycle(self, cycle_id: str) -> None:
        body = self._read_json()
        cycle = self.store.works.get_cycle(cycle_id)
        self._send_json(200, self.store.works.mark_cycle_ready(
            cycle["equipment_id"], cycle_id=cycle_id,
            confirmed_by=_pick_field(body, "confirmed_by", "confirmedBy",
                                     "operator", "by") or ""))

    def handle_cycle_handback_start_by_cycle(self, cycle_id: str) -> None:
        body = self._read_json()
        cycle = self.store.works.get_cycle(cycle_id)
        self._send_json(200, self.store.works.start_handback(
            cycle["equipment_id"], cycle_id=cycle_id,
            started_by=_pick_field(body, "started_by", "startedBy",
                                   "operator", "by") or ""))

    def handle_cycle_handback_complete_by_cycle(self, cycle_id: str) -> None:
        body = self._read_json()
        cycle = self.store.works.get_cycle(cycle_id)
        self._send_json(200, self.store.works.complete_handback(
            cycle["equipment_id"], cycle_id=cycle_id,
            confirmed_by=_pick_field(body, "confirmed_by", "confirmedBy",
                                     "operator", "by") or ""))

    def handle_cycle_handback_start(self, equipment_id: str) -> None:
        body = self._read_json()
        self._send_json(200, self.store.works.start_handback(
            equipment_id,
            cycle_id=_pick_field(body, "cycle_id", "cycleId"),
            started_by=_pick_field(body, "started_by", "startedBy",
                                   "operator", "by") or ""))

    def handle_cycle_handback_complete(self, equipment_id: str) -> None:
        body = self._read_json()
        self._send_json(200, self.store.works.complete_handback(
            equipment_id,
            cycle_id=_pick_field(body, "cycle_id", "cycleId"),
            confirmed_by=_pick_field(body, "confirmed_by", "confirmedBy",
                                     "operator", "by") or ""))

    def _build_receipt(self, terminal_id: Any, body: dict[str, Any],
                       order_no: Any = None) -> dict[str, Any]:
        if order_no is None:
            order_no = _pick_field(body, "order_no", "orderNo",
                                   "order_number", "orderNumber",
                                   "order_seq", "orderSeq", "order")
        installed = _pick_field(body, "installed", "installed_chapters",
                                "installedChapters", "state", "local_state")
        deleted = _pick_field(body, "deleted", "deleted_chapters",
                              "deletedChapters", "removed_chapters")
        return self.store.offline.submit_receipt(
            terminal_id=terminal_id, order_no=order_no,
            status=_pick_field(body, "status", "result") or "installed",
            installed=installed if isinstance(installed, list) else None,
            deleted=deleted if isinstance(deleted, list) else None,
            note=_pick_field(body, "note", "remark") or "")


def _require(body: dict[str, Any], key: str) -> Any:
    if key not in body or body[key] in (None, "", []):
        raise ManualError(f"缺少必填字段 {key}", code="missing_field")
    return body[key]


def _pick_field(body: dict[str, Any], *keys: str,
                default: Any = None) -> Any:
    """按候选键名取第一个存在且非 None 的字段（兼容不同客户端命名）。"""
    for key in keys:
        if key in body and body[key] is not None:
            return body[key]
    return default


def _int_field(body: dict[str, Any], key: str) -> int:
    value = body.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ManualError(f"字段 {key} 必须是整数", code="invalid_field")
    return value


def _match(pattern: str, path: str) -> Optional[dict[str, str]]:
    """极简模式匹配：``/chapters/{chapter_id}`` 形式。"""
    p_parts = [p for p in pattern.split("/") if p]
    a_parts = [p for p in path.split("/") if p]
    if len(p_parts) != len(a_parts):
        return None
    params: dict[str, str] = {}
    for pp, ap in zip(p_parts, a_parts):
        if pp.startswith("{") and pp.endswith("}"):
            params[pp[1:-1]] = ap
        elif pp != ap:
            return None
    return params


# (method, path-pattern) -> handler
ROUTES: dict[str, dict[str, Callable[..., None]]] = {
    "GET": {
        "/health": ManualHTTPRequestHandler.handle_health,
        "/chapters/{chapter_id}":
            ManualHTTPRequestHandler.handle_get_chapter,
        "/aliases": ManualHTTPRequestHandler.handle_list_aliases,
        "/resolve/legacy/{legacy_id}":
            ManualHTTPRequestHandler.handle_resolve_legacy,
        "/references/{ref_id}":
            ManualHTTPRequestHandler.handle_resolve_reference,
        "/chapters/{chapter_id}/collaboration":
            ManualHTTPRequestHandler.handle_get_collaboration,
        "/chapters/{chapter_id}/revisions":
            ManualHTTPRequestHandler.handle_list_revisions,
        "/chapters/{chapter_id}/revisions/{revision_id}":
            ManualHTTPRequestHandler.handle_get_revision,
        "/chapters/{chapter_id}/translations":
            ManualHTTPRequestHandler.handle_list_translations,
        "/chapters/{chapter_id}/translations/{translation_id}":
            ManualHTTPRequestHandler.handle_get_translation,
        "/chapters/{chapter_id}/read":
            ManualHTTPRequestHandler.handle_read_chapter,
        # ----- 检修工单 / 设备占用周期 -----
        "/work-orders": ManualHTTPRequestHandler.handle_work_order_list,
        "/work-orders/{work_order_id}":
            ManualHTTPRequestHandler.handle_work_order_get,
        "/equipment": ManualHTTPRequestHandler.handle_equipment_list,
        "/equipment/{equipment_id}":
            ManualHTTPRequestHandler.handle_equipment_get,
        "/equipment/{equipment_id}/cycle":
            ManualHTTPRequestHandler.handle_equipment_get,
        "/cycles/{cycle_id}": ManualHTTPRequestHandler.handle_cycle_get,
        # ----- 离线清单 / 撤回 / 分发下载 -----
        "/offline/manifests":
            ManualHTTPRequestHandler.handle_offline_list_manifests,
        "/offline/manifests/{manifest_id}":
            ManualHTTPRequestHandler.handle_offline_get_manifest,
        "/offline/lines/{product_line}/manifest":
            ManualHTTPRequestHandler.handle_offline_current_manifest,
        "/offline/lines/{product_line}/package":
            ManualHTTPRequestHandler.handle_offline_package,
        "/offline/lines/{product_line}/chapters/{chapter_id}/versions/{version}/content":
            ManualHTTPRequestHandler.handle_offline_distribution_content,
        "/offline/withdrawals":
            ManualHTTPRequestHandler.handle_offline_list_withdrawals,
        "/offline/withdrawals/{withdrawal_id}":
            ManualHTTPRequestHandler.handle_offline_get_withdrawal,
        "/offline/editions/{edition_id}/content":
            ManualHTTPRequestHandler.handle_offline_edition_content,
        "/offline/revocations":
            ManualHTTPRequestHandler.handle_offline_list_withdrawals,
        "/offline/revocations/{withdrawal_id}":
            ManualHTTPRequestHandler.handle_offline_get_withdrawal,
        "/manifests":
            ManualHTTPRequestHandler.handle_offline_list_manifests,
        "/manifests/{manifest_id}":
            ManualHTTPRequestHandler.handle_offline_get_manifest,
        "/product-lines/{product_line}/manifest":
            ManualHTTPRequestHandler.handle_offline_current_manifest,
        "/offline/product-lines/{product_line}/manifest":
            ManualHTTPRequestHandler.handle_offline_current_manifest,
        # ----- 终端登记与领单（GET 也支持 ?request_id=）-----
        "/terminals": ManualHTTPRequestHandler.handle_terminal_list,
        "/terminals/{terminal_id}":
            ManualHTTPRequestHandler.handle_terminal_get,
        "/terminals/{terminal_id}/pull":
            ManualHTTPRequestHandler.handle_terminal_pull_get,
        "/terminals/{terminal_id}/orders":
            ManualHTTPRequestHandler.handle_terminal_pull_get,
        "/terminal": ManualHTTPRequestHandler.handle_terminal_list,
        "/terminal/{terminal_id}":
            ManualHTTPRequestHandler.handle_terminal_get,
        "/terminal/{terminal_id}/pull":
            ManualHTTPRequestHandler.handle_terminal_pull_get,
        "/terminal/{terminal_id}/orders":
            ManualHTTPRequestHandler.handle_terminal_pull_get,
        # ----- /offline 前缀下的终端别名 -----
        "/offline/terminals": ManualHTTPRequestHandler.handle_terminal_list,
        "/offline/terminals/{terminal_id}":
            ManualHTTPRequestHandler.handle_terminal_get,
        "/offline/terminals/{terminal_id}/pull":
            ManualHTTPRequestHandler.handle_terminal_pull_get,
        "/offline/terminals/{terminal_id}/orders":
            ManualHTTPRequestHandler.handle_terminal_pull_get,
    },
    "POST": {
        "/chapters": ManualHTTPRequestHandler.handle_create_chapter,
        "/manuscripts": ManualHTTPRequestHandler.handle_create_manuscript,
        "/manuscripts/{legacy_id}/revoke":
            ManualHTTPRequestHandler.handle_revoke_manuscript,
        "/splits": ManualHTTPRequestHandler.handle_register_split,
        "/aliases": ManualHTTPRequestHandler.handle_propose_alias,
        "/aliases/{alias_name}/approve":
            ManualHTTPRequestHandler.handle_approve_alias,
        "/aliases/groups": ManualHTTPRequestHandler.handle_alias_group,
        "/references": ManualHTTPRequestHandler.handle_register_reference,
        "/references/{ref_id}/revoke":
            ManualHTTPRequestHandler.handle_revoke_reference,
        "/chapters/{chapter_id}/collaboration":
            ManualHTTPRequestHandler.handle_enable_collaboration,
        "/chapters/{chapter_id}/edits":
            ManualHTTPRequestHandler.handle_submit_edit,
        "/chapters/{chapter_id}/translations":
            ManualHTTPRequestHandler.handle_submit_translation,
        "/chapters/{chapter_id}/translations/{translation_id}/approve":
            ManualHTTPRequestHandler.handle_approve_translation,
        "/chapters/{chapter_id}/translations/{translation_id}/reject":
            ManualHTTPRequestHandler.handle_reject_translation,
        # ----- 检修工单 -----
        "/work-orders": ManualHTTPRequestHandler.handle_work_order_create,
        "/work-orders/{work_order_id}/steps/{step_id}/sign":
            ManualHTTPRequestHandler.handle_work_order_sign,
        "/work-orders/{work_order_id}/sign":
            ManualHTTPRequestHandler.handle_work_order_sign,
        "/work-orders/{work_order_id}/stop":
            ManualHTTPRequestHandler.handle_work_order_stop,
        # ----- 设备登记与占用周期 -----
        "/equipment": ManualHTTPRequestHandler.handle_equipment_register,
        "/equipment/{equipment_id}/ready":
            ManualHTTPRequestHandler.handle_cycle_ready,
        "/equipment/{equipment_id}/handback":
            ManualHTTPRequestHandler.handle_cycle_handback_start,
        "/equipment/{equipment_id}/handback/start":
            ManualHTTPRequestHandler.handle_cycle_handback_start,
        "/equipment/{equipment_id}/handback/complete":
            ManualHTTPRequestHandler.handle_cycle_handback_complete,
        "/equipment/{equipment_id}/return":
            ManualHTTPRequestHandler.handle_cycle_handback_start,
        "/equipment/{equipment_id}/return/complete":
            ManualHTTPRequestHandler.handle_cycle_handback_complete,
        "/cycles/{cycle_id}/ready":
            ManualHTTPRequestHandler.handle_cycle_ready_by_cycle,
        "/cycles/{cycle_id}/handback":
            ManualHTTPRequestHandler.handle_cycle_handback_start_by_cycle,
        "/cycles/{cycle_id}/handback/complete":
            ManualHTTPRequestHandler.handle_cycle_handback_complete_by_cycle,
        # ----- 离线清单发布 -----
        "/offline/manifests":
            ManualHTTPRequestHandler.handle_offline_publish,
        "/offline/publish":
            ManualHTTPRequestHandler.handle_offline_publish,
        "/offline/lists":
            ManualHTTPRequestHandler.handle_offline_publish,
        "/manifests":
            ManualHTTPRequestHandler.handle_offline_publish,
        # ----- 章版永久撤回与影响报告 -----
        "/offline/withdrawals":
            ManualHTTPRequestHandler.handle_offline_withdraw,
        "/offline/withdraw":
            ManualHTTPRequestHandler.handle_offline_withdraw,
        "/offline/revocations":
            ManualHTTPRequestHandler.handle_offline_withdraw,
        "/offline/editions/withdraw":
            ManualHTTPRequestHandler.handle_offline_withdraw,
        "/offline/editions/{edition_id}/withdraw":
            ManualHTTPRequestHandler.handle_offline_edition_withdraw,
        # ----- 终端登记 -----
        "/terminals": ManualHTTPRequestHandler.handle_terminal_register,
        "/terminal": ManualHTTPRequestHandler.handle_terminal_register,
        "/terminals/register":
            ManualHTTPRequestHandler.handle_terminal_register,
        "/offline/terminals":
            ManualHTTPRequestHandler.handle_terminal_register,
        "/offline/pull":
            ManualHTTPRequestHandler.handle_offline_pull_body,
        "/offline/orders":
            ManualHTTPRequestHandler.handle_offline_pull_body,
        "/offline/receipts":
            ManualHTTPRequestHandler.handle_receipt_global,
        # ----- 终端领单（请求号幂等）-----
        "/terminals/{terminal_id}/pull":
            ManualHTTPRequestHandler.handle_terminal_pull_post,
        "/terminals/{terminal_id}/orders":
            ManualHTTPRequestHandler.handle_terminal_pull_post,
        "/terminals/{terminal_id}/fetch":
            ManualHTTPRequestHandler.handle_terminal_pull_post,
        "/terminal/{terminal_id}/pull":
            ManualHTTPRequestHandler.handle_terminal_pull_post,
        "/terminal/{terminal_id}/orders":
            ManualHTTPRequestHandler.handle_terminal_pull_post,
        "/offline/terminals/{terminal_id}/pull":
            ManualHTTPRequestHandler.handle_terminal_pull_post,
        "/offline/terminals/{terminal_id}/orders":
            ManualHTTPRequestHandler.handle_terminal_pull_post,
        # ----- 安装回执 -----
        "/terminals/{terminal_id}/receipts":
            ManualHTTPRequestHandler.handle_terminal_receipt,
        "/terminals/{terminal_id}/receipt":
            ManualHTTPRequestHandler.handle_terminal_receipt,
        "/terminals/{terminal_id}/ack":
            ManualHTTPRequestHandler.handle_terminal_receipt,
        "/terminal/{terminal_id}/receipts":
            ManualHTTPRequestHandler.handle_terminal_receipt,
        "/offline/terminals/{terminal_id}/receipts":
            ManualHTTPRequestHandler.handle_terminal_receipt,
        "/offline/terminals/{terminal_id}/receipt":
            ManualHTTPRequestHandler.handle_terminal_receipt,
        "/orders/{order_no}/receipt":
            ManualHTTPRequestHandler.handle_order_receipt,
        "/receipts": ManualHTTPRequestHandler.handle_receipt_global,
    },
    "DELETE": {
        "/manuscripts/{legacy_id}":
            ManualHTTPRequestHandler.handle_delete_manuscript,
        "/chapters/{chapter_id}/retire":
            ManualHTTPRequestHandler.handle_retire_chapter,
    },
}


def build_server(host: str = "127.0.0.1", port: int = 8080,
                 store: Optional[Store] = None,
                 persist_path: Optional[str] = None
                 ) -> ThreadingHTTPServer:
    handler = ManualHTTPRequestHandler
    store = store or Store()
    if persist_path:
        store.set_persist_path(persist_path)
        store.load()
    handler.store = store
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.manual_store = store  # type: ignore[attr-defined]
    return httpd


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="旧手册拆分兼容别名 HTTP 服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--data", default=None,
                        help="JSON 状态文件；省略则不持久化")
    args = parser.parse_args()

    httpd = build_server(args.host, args.port, persist_path=args.data)
    print(f"manual-split 服务监听 http://{args.host}:{args.port}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()

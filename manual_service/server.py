"""纯标准库 HTTP 服务，把 :mod:`manual_service.store` 的领域能力暴露为 JSON API。"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from .store import (
    ManualError,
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


def _require(body: dict[str, Any], key: str) -> Any:
    if key not in body or body[key] in (None, "", []):
        raise ManualError(f"缺少必填字段 {key}", code="missing_field")
    return body[key]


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
    },
    "DELETE": {
        "/manuscripts/{legacy_id}":
            ManualHTTPRequestHandler.handle_delete_manuscript,
        "/chapters/{chapter_id}/retire":
            ManualHTTPRequestHandler.handle_retire_chapter,
    },
}


def build_server(host: str = "127.0.0.1", port: int = 8080,
                 store: Optional[Store] = None
                 ) -> ThreadingHTTPServer:
    handler = ManualHTTPRequestHandler
    handler.store = store or Store()
    httpd = ThreadingHTTPServer((host, port), handler)
    return httpd


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="旧手册拆分兼容别名 HTTP 服务")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()

    httpd = build_server(args.host, args.port)
    print(f"manual-split 服务监听 http://{args.host}:{args.port}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()

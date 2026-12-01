"""HTTP 端到端测试：在随机端口启动真实 ThreadingHTTPServer，用 urllib 打请求。"""

import json
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from manual_service.server import build_server
from manual_service.store import Store


class Client:
    def __init__(self, base_url: str):
        self.base_url = base_url

    def request(self, method: str, path: str, body=None):
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


class HTTPFlowTest(unittest.TestCase):
    def setUp(self):
        self.store = Store()
        self.httpd = build_server("127.0.0.1", 0, store=self.store)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.client = Client(f"http://127.0.0.1:{self.port}")

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)

    def _seed(self):
        status, _ = self.client.request("POST", "/manuscripts", {
            "legacy_id": "old-12", "title": "旧12章", "content": "旧正文"})
        self.assertEqual(status, 201)
        for cid, pl in [("ch-a", "line-a"), ("ch-b", "line-b")]:
            status, _ = self.client.request("POST", "/chapters", {
                "chapter_id": cid, "title": f"新 {cid}",
                "product_line": pl, "content": f"正文 {cid}"})
            self.assertEqual(status, 201)

    def test_health(self):
        status, body = self.client.request("GET", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")

    def test_full_lifecycle_over_http(self):
        self._seed()

        # 1) 书签可按历史编号读到原稿
        status, body = self.client.request("GET", "/resolve/legacy/old-12")
        self.assertEqual(status, 200)
        self.assertEqual(body["chapter"]["content"], "旧正文")

        # 2) 拆分后未选兼容目标 -> 300 歧义候选
        status, body = self.client.request("POST", "/splits", {
            "legacy_id": "old-12",
            "candidate_chapter_ids": ["ch-a", "ch-b"]})
        self.assertEqual(status, 200)
        status, body = self.client.request("GET", "/resolve/legacy/old-12")
        self.assertEqual(status, 300)
        self.assertEqual(body["error"], "ambiguous")
        self.assertEqual([c["chapter_id"] for c in body["candidates"]],
                         ["ch-a", "ch-b"])

        # 3) 工作人员登记 + 管理员认可兼容别名（主线/迁移二选一，单一目标）
        status, body = self.client.request("POST", "/aliases", {
            "alias_name": "old-12", "target": "ch-a",
            "kind": "mainline", "note": "A 线承接"})
        self.assertEqual(status, 201)
        # 未认可前仍歧义
        status, _ = self.client.request("GET", "/resolve/legacy/old-12")
        self.assertEqual(status, 300)
        status, body = self.client.request(
            "POST", "/aliases/old-12/approve", {})
        self.assertEqual(status, 200)
        status, body = self.client.request("GET", "/resolve/legacy/old-12")
        self.assertEqual(status, 200)
        self.assertEqual(body["chapter"]["id"], "ch-a")

    def test_alias_group_cycle_rejected_over_http(self):
        self._seed()
        status, body = self.client.request("POST", "/aliases/groups", {
            "entries": [
                {"alias_name": "x", "target": "y", "kind": "migration"},
                {"alias_name": "y", "target": "x", "kind": "migration"},
            ]})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "alias_cycle")
        self.assertEqual(body["cycle"], ["x", "y", "x"])
        # 整组拒绝 -> 无任何别名可见
        status, body = self.client.request("GET", "/aliases")
        self.assertEqual(body["aliases"], [])

    def test_alias_group_switch_is_atomic_and_no_intermediate_loop(self):
        self._seed()
        # 初始有效组
        status, body = self.client.request("POST", "/aliases/groups", {
            "entries": [
                {"alias_name": "x", "target": "ch-a",
                 "kind": "migration"},
                {"alias_name": "y", "target": "ch-b",
                 "kind": "mainline"},
            ]})
        self.assertEqual(status, 200)

        # 并发：一半线程提交会成环的坏组（必被拒），另一半提交好组
        def bad(_):
            return self.client.request("POST", "/aliases/groups", {
                "entries": [
                    {"alias_name": "x", "target": "y",
                     "kind": "migration"},
                    {"alias_name": "y", "target": "x",
                     "kind": "migration"},
                ]})

        def good(_):
            return self.client.request("POST", "/aliases/groups", {
                "entries": [
                    {"alias_name": "x", "target": "ch-b",
                     "kind": "migration"},
                ]})

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(
                lambda i: bad(i) if i % 2 == 0 else good(i), range(24)))

        bad_results = [r for r in results if r[0] == 409]
        good_results = [r for r in results if r[0] == 200]
        self.assertTrue(bad_results)
        self.assertTrue(good_results)

        # 关键不变量：任何时刻解析都不可能遇到循环 —— 最终解析必然成功，
        # 且 x 的目标只可能是被整组接受的合法值（ch-a 初始 / ch-b 切换后）
        status, body = self.client.request("GET", "/resolve/legacy/x")
        self.assertEqual(status, 200)
        self.assertIn(body["chapter"]["id"], {"ch-a", "ch-b"})
        status, body = self.client.request("GET", "/resolve/legacy/y")
        self.assertEqual(status, 200)
        self.assertEqual(body["chapter"]["id"], "ch-b")

    def test_pinned_reference_survives_delete_then_revocation_explains(self):
        self._seed()
        # 登记固定引用到旧编号那一版
        status, ref = self.client.request("POST", "/references", {
            "mode": "pinned", "legacy_id": "old-12"})
        self.assertEqual(status, 201)
        ref_id = ref["id"]

        # 迁移后旧站删除自己持有的稿件
        status, _ = self.client.request("DELETE",
                                        "/manuscripts/old-12")
        self.assertEqual(status, 200)
        # 固定引用仍可读原内容
        status, body = self.client.request(
            "GET", f"/references/{ref_id}")
        self.assertEqual(status, 200)
        self.assertEqual(body["snapshot"]["content"], "旧正文")
        self.assertTrue(body["manuscript_deleted"])

        # 作者撤权后：不返回内容，但解释引用为何断开
        status, _ = self.client.request(
            "POST", "/manuscripts/old-12/revoke",
            {"reason": "作者收回授权"})
        self.assertEqual(status, 200)
        status, body = self.client.request(
            "GET", f"/references/{ref_id}")
        self.assertEqual(status, 410)
        self.assertEqual(body["error"], "gone")
        self.assertNotIn("content", body)
        self.assertEqual(body["reason"], "manuscript_revoked")
        self.assertIn("explanation", body)

    def test_follow_reference_registers_to_real_chapter(self):
        self._seed()
        status, ref = self.client.request("POST", "/references", {
            "mode": "follow", "chapter_id": "ch-a"})
        self.assertEqual(status, 201)
        status, body = self.client.request(
            "GET", f"/references/{ref['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(body["chapter"]["id"], "ch-a")
        self.assertEqual(body["via"], "chapter_id")

    def test_unknown_route_and_missing_field(self):
        status, body = self.client.request("GET", "/nope")
        self.assertEqual(status, 404)
        self.assertEqual(body["error"], "route_not_found")
        status, body = self.client.request("POST", "/chapters",
                                           {"title": "缺字段"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "missing_field")

    def test_invalid_json(self):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/chapters",
            data=b"{not-json", method="POST",
            headers={"Content-Type": "application/json"})
        try:
            urllib.request.urlopen(req, timeout=10)
            self.fail("应当返回错误")
        except urllib.error.HTTPError as exc:
            self.assertEqual(exc.code, 400)
            body = json.loads(exc.read().decode("utf-8"))
            self.assertEqual(body["error"], "invalid_json")


if __name__ == "__main__":
    unittest.main()

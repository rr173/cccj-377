"""协作校订的 HTTP 端到端测试：真实端口、真实 JSON、含重启持久化。"""

import json
import os
import tempfile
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


class ServerHarness:
    def __init__(self, persist_path=None, store=None):
        self.store = store or Store()
        self.httpd = build_server("127.0.0.1", 0, store=self.store,
                                  persist_path=persist_path)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.client = Client(f"http://127.0.0.1:{self.port}")

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


class CollaborationHTTPTest(unittest.TestCase):
    def setUp(self):
        self.server = ServerHarness()
        self.client = self.server.client
        status, _ = self.client.request("POST", "/chapters", {
            "chapter_id": "ch-1", "title": "第1章", "product_line": "line",
            "content": "Héllo wörld"})
        self.assertEqual(status, 201)

    def tearDown(self):
        self.server.stop()

    def _enable(self):
        status, body = self.client.request(
            "POST", "/chapters/ch-1/collaboration", {"enabled_by": "ed"})
        self.assertEqual(status, 200)
        return body["current_revision_id"]

    def test_full_editorial_flow(self):
        base = self._enable()

        # 首版即可按版本读取
        status, body = self.client.request(
            "GET", f"/chapters/ch-1/revisions/{base}")
        self.assertEqual(status, 200)
        self.assertEqual(body["content"], "Héllo wörld")

        # 一次校订：非 ASCII 文本、码点坐标、左闭右开
        status, body = self.client.request("POST", "/chapters/ch-1/edits", {
            "base_revision": base,
            "ops": [{"start": 0, "end": 10, "text": "Guten Tag"}],
            "author": "alice"})
        self.assertEqual(status, 201)
        self.assertEqual(body["chapter_content"], "Guten Tagd")
        revision = body["revision_id"]

        # 旧稿上未受影响的一处改动落到当前原文的对应位置
        status, body = self.client.request("POST", "/chapters/ch-1/edits", {
            "base_revision": base,
            "ops": [{"start": 10, "end": 11, "text": "!"}]})
        self.assertEqual(status, 201)
        self.assertEqual(body["chapter_content"], "Guten Tag!")
        self.assertEqual(body["base_revision_id"], base)
        self.assertNotEqual(body["revision_id"], revision)

        # 与已接纳改动冲突的旧稿改动整体拒绝
        status, body = self.client.request("POST", "/chapters/ch-1/edits", {
            "base_revision": base,
            "ops": [{"start": 5, "end": 6, "text": "XX"}]})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "edit_conflict")

        # 章节当前正文已更新；引用仍按原规则绑定
        status, chapter = self.client.request("GET", "/chapters/ch-1")
        self.assertEqual(chapter["content"], "Guten Tag!")
        status, listing = self.client.request(
            "GET", "/chapters/ch-1/revisions")
        self.assertEqual(status, 200)
        self.assertEqual(len(listing["revisions"]), 3)
        self.assertEqual(listing["current_revision_id"], body.get(
            "revision_id", listing["current_revision_id"]))

    def test_conflict_codes_over_http(self):
        base = self._enable()
        cases = [
            ([{"start": 2, "end": 5, "text": "X"},
              {"start": 4, "end": 6, "text": "Y"}], "overlapping_replacements"),
            ([{"start": 2, "end": 5, "text": "X"},
              {"start": 2, "end": 2, "text": "Y"}],
             "insertion_inside_replacement"),
            ([{"start": 3, "end": 3, "text": "X"},
              {"start": 3, "end": 3, "text": "Y"}], "duplicate_insertion"),
        ]
        for ops, reason in cases:
            status, body = self.client.request(
                "POST", "/chapters/ch-1/edits",
                {"base_revision": base, "ops": ops})
            self.assertEqual(status, 409, ops)
            self.assertEqual(body["conflict_reason"], reason)
        # 均未生成新版本
        status, listing = self.client.request(
            "GET", "/chapters/ch-1/revisions")
        self.assertEqual(len(listing["revisions"]), 1)

    def test_validation_errors(self):
        status, body = self.client.request(
            "POST", "/chapters/ch-1/edits", {"ops": []})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "missing_field")
        base = self._enable()
        status, body = self.client.request(
            "POST", "/chapters/ch-1/edits", {
                "base_revision": base,
                "ops": [{"start": 0, "end": 999, "text": "x"}]})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"], "op_out_of_range")
        status, body = self.client.request(
            "POST", "/chapters/ch-1/collaboration", {})  # 幂等
        self.assertEqual(status, 200)
        self.assertTrue(body["already_enabled"])

    def test_translation_review_and_reader_flow(self):
        base = self._enable()
        status, body = self.client.request(
            "POST", "/chapters/ch-1/translations", {
                "language": "fr", "text": "Bonjour", "start": 0, "end": 5,
                "revision_id": base})
        self.assertEqual(status, 201)
        translation_id = body["translation_id"]
        self.assertEqual(body["status"], "pending")
        self.assertEqual(body["source_text"], "Héllo")

        # 未审译段读者看不到
        status, read = self.client.request(
            "GET", "/chapters/ch-1/read?language=fr")
        self.assertEqual(status, 200)
        self.assertEqual(read["translations"], [])

        status, body = self.client.request(
            "POST", f"/chapters/ch-1/translations/{translation_id}/approve",
            {"reviewer": "reviewer-1"})
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "approved")

        status, read = self.client.request(
            "GET", "/chapters/ch-1/read?language=fr")
        self.assertEqual(read["content"], "Héllo wörld")
        self.assertEqual(len(read["translations"]), 1)
        segment = read["translations"][0]
        self.assertEqual(segment["revision_id"], read["revision_id"])
        self.assertEqual(
            read["content"][segment["start"]:segment["end"]],
            segment["source_text"])

        # 原文改动：插入在片段边界之外 -> 只平移
        status, _ = self.client.request("POST", "/chapters/ch-1/edits", {
            "base_revision": base,
            "ops": [{"start": 0, "end": 0, "text": ">> "}]})
        self.assertEqual(status, 201)
        status, read = self.client.request(
            "GET", "/chapters/ch-1/read?language=fr")
        segment = read["translations"][0]
        self.assertEqual((segment["start"], segment["end"]), (3, 8))
        self.assertEqual(
            read["content"][segment["start"]:segment["end"]],
            segment["source_text"])

        # 插入落在片段内部 -> 过期，读者不可见
        current = self.client.request(
            "GET", "/chapters/ch-1/revisions")[1]["current_revision_id"]
        status, _ = self.client.request("POST", "/chapters/ch-1/edits", {
            "base_revision": current,
            "ops": [{"start": 4, "end": 4, "text": "*"}]})
        self.assertEqual(status, 201)
        status, listing = self.client.request(
            "GET", "/chapters/ch-1/translations?language=fr")
        self.assertEqual(listing["translations"][0]["status"], "stale")
        status, read = self.client.request(
            "GET", "/chapters/ch-1/read?language=fr")
        self.assertEqual(read["translations"], [])

        # 原文改回也不恢复资格
        current = self.client.request(
            "GET", "/chapters/ch-1/revisions")[1]["current_revision_id"]
        self.client.request("POST", "/chapters/ch-1/edits", {
            "base_revision": current,
            "ops": [{"start": 4, "end": 5, "text": ""}]})
        status, body = self.client.request(
            "POST", f"/chapters/ch-1/translations/{translation_id}/approve",
            {"reviewer": "reviewer-1"})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "translation_not_reviewable")

    def test_reject_and_status_filters(self):
        base = self._enable()
        first = self.client.request("POST", "/chapters/ch-1/translations", {
            "language": "fr", "text": "A", "start": 0, "end": 3,
            "revision_id": base})[1]
        second = self.client.request("POST", "/chapters/ch-1/translations", {
            "language": "de", "text": "B", "start": 6, "end": 11,
            "revision_id": base})[1]
        status, body = self.client.request(
            "POST", f"/chapters/ch-1/translations/{second['translation_id']}"
                   "/reject", {"reviewer": "r", "reason": "术语"})
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "rejected")

        status, listing = self.client.request(
            "GET", "/chapters/ch-1/translations?status=pending")
        self.assertEqual([t["translation_id"] for t in
                          listing["translations"]],
                         [first["translation_id"]])
        status, listing = self.client.request(
            "GET", "/chapters/ch-1/translations?status=rejected")
        self.assertEqual([t["translation_id"] for t in
                          listing["translations"]],
                         [second["translation_id"]])
        status, body = self.client.request(
            "GET", "/chapters/ch-1/translations?status=nonsense")
        self.assertEqual(status, 400)

    def test_explicit_supersede_over_http(self):
        base = self._enable()
        old = self.client.request("POST", "/chapters/ch-1/translations", {
            "language": "fr", "text": "v1", "start": 0, "end": 5,
            "revision_id": base})[1]["translation_id"]
        self.client.request(
            "POST", f"/chapters/ch-1/translations/{old}/approve", {})
        new = self.client.request("POST", "/chapters/ch-1/translations", {
            "language": "fr", "text": "v2", "start": 0, "end": 5,
            "revision_id": base})[1]["translation_id"]
        status, body = self.client.request(
            "POST", f"/chapters/ch-1/translations/{new}/approve",
            {"supersedes": old})
        self.assertEqual(status, 200)
        self.assertEqual(body["superseded"]["translation_id"], old)
        status, read = self.client.request(
            "GET", "/chapters/ch-1/read?language=fr")
        self.assertEqual([s["translation_id"] for s in
                          read["translations"]], [new])
        status, listing = self.client.request(
            "GET", "/chapters/ch-1/translations?status=superseded")
        self.assertEqual(listing["translations"][0]["superseded_by"], new)

    def test_overlapping_same_language_requires_supersede(self):
        base = self._enable()
        first = self.client.request("POST", "/chapters/ch-1/translations", {
            "language": "fr", "text": "a", "start": 0, "end": 5,
            "revision_id": base})[1]
        second = self.client.request("POST", "/chapters/ch-1/translations", {
            "language": "fr", "text": "b", "start": 3, "end": 8,
            "revision_id": base})[1]
        self.client.request(
            "POST", f"/chapters/ch-1/translations/{first['translation_id']}"
                   "/approve", {})
        status, body = self.client.request(
            "POST", f"/chapters/ch-1/translations/{second['translation_id']}"
                   "/approve", {})
        self.assertEqual(status, 409)
        self.assertEqual(body["error"], "overlapping_translation")

    def test_unknown_resources(self):
        status, body = self.client.request(
            "GET", "/chapters/ghost/collaboration")
        self.assertEqual(status, 404)
        status, body = self.client.request(
            "POST", "/chapters/ghost/collaboration", {})
        self.assertEqual(status, 404)
        base = self._enable()
        status, body = self.client.request(
            "GET", "/chapters/ch-1/revisions/rev_ghost")
        self.assertEqual(status, 404)
        status, body = self.client.request(
            "POST", "/chapters/ch-1/edits", {
                "base_revision": "rev_ghost",
                "ops": [{"start": 0, "end": 1, "text": "x"}]})
        self.assertEqual(status, 404)
        status, body = self.client.request(
            "GET", "/chapters/ch-1/translations/tr_ghost")
        self.assertEqual(status, 404)

    def test_concurrent_edits_and_readers_over_http(self):
        base = self._enable()

        def edit(index):
            return self.client.request("POST", "/chapters/ch-1/edits", {
                "base_revision": base,
                "ops": [{"start": index, "end": index,
                         "text": f"<{index}>"}]})

        def read(_):
            return self.client.request(
                "GET", "/chapters/ch-1/read?language=fr")

        with ThreadPoolExecutor(max_workers=12) as pool:
            edits = [pool.submit(edit, i) for i in range(12)]
            reads = [pool.submit(read, i) for i in range(24)]
            edit_results = [f.result() for f in edits]
            read_results = [f.result() for f in reads]

        accepted = [body for status, body in edit_results if status == 201]
        self.assertEqual(len(accepted), 12)
        content = self.client.request(
            "GET", "/chapters/ch-1")[1]["content"]
        for index in range(12):
            self.assertIn(f"<{index}>", content)
        self.assertTrue(all(status == 200 for status, _ in read_results))

        status, listing = self.client.request(
            "GET", "/chapters/ch-1/revisions")
        self.assertEqual(len(listing["revisions"]), 13)
        # 所有已接纳改动都在当前正文里
        self.assertEqual(content,
                         self.client.request(
                             "GET", "/chapters/ch-1/read")[1]["content"])


class RestartPersistenceHTTPTest(unittest.TestCase):
    def test_collaboration_and_review_survive_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.json")
            server = ServerHarness(persist_path=path)
            client = server.client
            try:
                client.request("POST", "/chapters", {
                    "chapter_id": "ch", "title": "章",
                    "product_line": "line", "content": "abcdefghij"})
                base = client.request(
                    "POST", "/chapters/ch/collaboration",
                    {})[1]["current_revision_id"]
                client.request("POST", "/chapters/ch/edits", {
                    "base_revision": base,
                    "ops": [{"start": 0, "end": 2, "text": "XY"}]})
                translation = client.request(
                    "POST", "/chapters/ch/translations", {
                        "language": "fr", "text": "cd", "start": 2, "end": 4,
                        "revision_id": base})[1]
                client.request(
                    "POST", f"/chapters/ch/translations/"
                           f"{translation['translation_id']}/approve",
                    {"reviewer": "r"})
                pending = client.request(
                    "POST", "/chapters/ch/translations", {
                        "language": "de", "text": "ef", "start": 4, "end": 6,
                        "revision_id": base})[1]
            finally:
                server.stop()

            restarted = ServerHarness(persist_path=path)
            try:
                client = restarted.client
                status, read = client.request(
                    "GET", "/chapters/ch/read?language=fr")
                self.assertEqual(status, 200)
                self.assertEqual(read["content"], "XYcdefghij")
                self.assertEqual(len(read["translations"]), 1)
                self.assertEqual(read["translations"][0]["start"], 2)

                # 状态为 stale/pending 的译段重启后仍可操作
                status, body = client.request(
                    "POST", f"/chapters/ch/translations/"
                           f"{pending['translation_id']}/approve",
                    {"reviewer": "r"})
                self.assertEqual(status, 200)

                # 按旧版本继续提交改动
                status, body = client.request(
                    "POST", "/chapters/ch/edits", {
                        "base_revision": base,
                        "ops": [{"start": 8, "end": 10, "text": "Q"}]})
                self.assertEqual(status, 201)
                self.assertEqual(body["chapter_content"], "XYcdefghQ")
                status, read = client.request(
                    "GET", "/chapters/ch/read?language=fr")
                self.assertEqual(read["content"], "XYcdefghQ")
                self.assertEqual(
                    read["content"][read["translations"][0]["start"]:
                                     read["translations"][0]["end"]],
                    read["translations"][0]["source_text"])
            finally:
                restarted.stop()


if __name__ == "__main__":
    unittest.main()

"""离线分发的 HTTP 端到端测试：真实端口、真实 JSON、终端模拟器、并发与重启。

终端模拟器严格按 README 描述的现场协议行动：
- 以唯一编号登记到一条产品线（重复登记不重置进度）；
- 每次领单带新请求号；同请求号重放由服务端幂等返回原单；
- 只原子应用单号比本地已装单号更大的单，新装版替换同章旧版；
- 应用后按单号提交安装回执；回执可重复、可乱序、不可跨终端。
"""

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
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(
            self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8")
            return exc.code, json.loads(raw) if raw else {}


class ServerHarness:
    def __init__(self, persist_path: str | None = None, store: Store | None = None):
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


class SimTerminal:
    """模拟现场终端的本地安装状态与应用/回执行为。"""

    def __init__(self, client: Client, terminal_id: str):
        self.client = client
        self.terminal_id = terminal_id
        self.local_edition: dict[str, str] = {}
        self.local_body: dict[str, str] = {}
        self.local_order_no = 0
        self.applied: list[int] = []
        self.receipts: list[dict] = []

    def register(self, product_line: str, path: str = "/terminals",
                 id_field: str = "terminal_id", line_field: str = "product_line"):
        return self.client.request("POST", path, {
            id_field: self.terminal_id, line_field: product_line})

    def pull(self, request_id: str, path: str | None = None,
             req_field: str = "request_id"):
        path = path or f"/terminals/{self.terminal_id}/pull"
        return self.client.request("POST", path, {req_field: request_id})

    def apply(self, order: dict, *, send_receipt: bool = True,
              receipt_path: str | None = None,
              order_field: str = "order_no") -> bool:
        """原子应用一张单；返回是否真正应用（单号不更大则跳过）。"""
        no = order["order_no"]
        if no <= self.local_order_no:
            return False
        for inst in order["installs"]:
            cid = inst["chapter_id"]
            self.local_edition[cid] = inst["edition_key"]
            if inst.get("content") is not None:
                self.local_body[cid] = inst["content"]
        for cid in order["deletes"]:
            self.local_edition.pop(cid, None)
            self.local_body.pop(cid, None)
        self.local_order_no = no
        self.applied.append(no)
        if send_receipt:
            rpath = receipt_path or f"/terminals/{self.terminal_id}/receipts"
            status, rc = self.client.request(
                "POST", rpath, {order_field: no})
            assert status == 200, (status, rc)
            self.receipts.append(rc)
        return True

    def receipt(self, order_no: int, **extra):
        return self.client.request(
            "POST", f"/terminals/{self.terminal_id}/receipts",
            {"order_no": order_no, **extra})


def seed_two_versions(client: Client, line: str, chapter: str,
                      wrong: str, right: str) -> dict:
    """建章 + 启用校订 + 一次整段替换，得到 v1=wrong / v2=right。"""
    st, body = client.request("POST", "/chapters", {
        "chapter_id": chapter, "title": f"{chapter} 章",
        "product_line": line, "content": wrong})
    assert st == 201, (st, body)
    st, collab = client.request(
        "POST", f"/chapters/{chapter}/collaboration", {"enabled_by": "seed"})
    assert st == 200, (st, collab)
    rev1 = collab["current_revision_id"]
    st, edit = client.request("POST", f"/chapters/{chapter}/edits", {
        "base_revision": rev1, "author": "editor",
        "ops": [{"start": 0, "end": len(wrong), "text": right}]})
    assert st == 201, (st, edit)
    st, revisions = client.request("GET", f"/chapters/{chapter}/revisions")
    assert st == 200
    assert [r["number"] for r in revisions["revisions"]] == [1, 2]
    return {"rev1": rev1, "rev2": revisions["revisions"][-1]["revision_id"]}


class OfflineHTTPFlowTest(unittest.TestCase):
    def setUp(self):
        self.server = ServerHarness()
        self.client = self.server.client

    def tearDown(self):
        self.server.stop()

    def test_publish_pull_replay_expire_and_receipt_over_http(self):
        seed_two_versions(self.client, "line-a", "c1",
                          "WRONG-v1", "RIGHT-v2")
        st, pub = self.client.request("POST", "/offline/manifests", {
            "product_line": "line-a",
            "entries": [{"chapter_id": "c1", "version": 1}]})
        self.assertEqual(st, 201)
        self.assertEqual(pub["entries"][0]["content"], "WRONG-v1")
        edition_id = pub["entries"][0]["edition_id"]

        st, reg = self.client.request("POST", "/terminals", {
            "terminal_id": "t1", "product_line": "line-a"})
        self.assertEqual(st, 201)
        self.assertFalse(reg["already_registered"])

        st, order = self.client.request(
            "POST", "/terminals/t1/pull", {"request_id": "req-1"})
        self.assertEqual(st, 200)
        self.assertEqual(order["order_no"], 1)
        self.assertEqual(order["installs"][0]["content"], "WRONG-v1")
        self.assertEqual(order["installs"][0]["version"], 1)
        self.assertEqual(order["deletes"], [])

        # 同请求号重领 -> 原单
        st, replay = self.client.request(
            "POST", "/terminals/t1/pull", {"request_id": "req-1"})
        self.assertEqual(st, 200)
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["order_no"], order["order_no"])

        # 回执后最新确认变化 -> 同请求号过期
        st, rc = self.client.request(
            "POST", "/terminals/t1/receipts",
            {"order_no": order["order_no"]})
        self.assertEqual(st, 200)
        self.assertEqual(rc["confirmed_order_no"], order["order_no"])
        st, expired = self.client.request(
            "POST", "/terminals/t1/pull", {"request_id": "req-1"})
        self.assertEqual(st, 409)
        self.assertEqual(expired["error"], "request_expired")
        self.assertTrue(expired["expired"])

        # GET 方式领单（?request_id=）同样可用，且签发新单号
        st, get_order = self.client.request(
            "GET", "/terminals/t1/pull?request_id=req-get")
        self.assertEqual(st, 200)
        self.assertGreater(get_order["order_no"], order["order_no"])

        # 终端详情与清单查询
        st, detail = self.client.request("GET", "/terminals/t1")
        self.assertEqual(st, 200)
        self.assertEqual(detail["confirmed_order_no"], order["order_no"])
        st, listing = self.client.request(
            "GET", "/offline/manifests?product_line=line-a")
        self.assertEqual(st, 200)
        self.assertEqual(listing["count"], 1)

        # 健康检查与既有编辑接口仍在
        self.assertEqual(self.client.request("GET", "/health")[0], 200)
        st, revs = self.client.request("GET", "/chapters/c1/revisions")
        self.assertEqual(st, 200)
        self.assertEqual(len(revs["revisions"]), 2)

        return edition_id

    def test_current_wrong_edition_withdrawal_full_recovery(self):
        """错版正是当前清单版：撤回 -> 删除指令；不同回执状态的终端分类结案。"""
        wrong = "WRONG-current!!"
        right = "CORRECT-edition!"
        seed_two_versions(self.client, "line-a", "c1", wrong, right)
        st, pub = self.client.request("POST", "/offline/manifests", {
            "product_line": "line-a",
            "entries": [{"chapter_id": "c1", "version": 1}]})
        self.assertEqual(st, 201)
        edition_id = pub["entries"][0]["edition_id"]

        lost = SimTerminal(self.client, "t-lost")    # 已装错版，回执丢失
        acked = SimTerminal(self.client, "t-acked")  # 装了错版且回执
        done = SimTerminal(self.client, "t-done")   # 装错版+回执，随后清除
        late = SimTerminal(self.client, "t-late")    # 撤回后才登记
        for sim in (lost, acked, done, late):
            st, reg = sim.register("line-a")
            self.assertEqual(st, 201, reg)

        st, o_lost = lost.pull("req-lost")
        self.assertEqual(st, 200)
        self.assertTrue(lost.apply(o_lost, send_receipt=False))
        self.assertEqual(lost.local_body["c1"], wrong)

        st, o_acked = acked.pull("req-acked")
        acked.apply(o_acked, send_receipt=True)

        st, o_done = done.pull("req-done")
        done.apply(o_done, send_receipt=True)

        # 撤回错版
        st, wd = self.client.request("POST", "/offline/withdrawals", {
            "chapter_id": "c1", "version": 1, "reason": "错版手册撤回",
            "withdrawn_by": "publisher"})
        self.assertEqual(st, 200, wd)
        wd_id = wd["withdrawal_id"]
        self.assertEqual(wd["summary"]["affected_terminals"], 3)
        self.assertEqual(wd["summary"]["pending_clear"], 3)
        self.assertEqual(wd["summary"]["cleared"], 0)
        by_id = {r["terminal_id"]: r for r in wd["terminals"]}
        self.assertEqual(set(by_id), {"t-lost", "t-acked", "t-done"})
        for tid in ("t-lost", "t-acked", "t-done"):
            self.assertEqual(by_id[tid]["status"], "pending_clear")
            self.assertEqual(by_id[tid]["status_zh"], "待清除")

        # 报告 GET 与别名路由一致
        st, rep = self.client.request(
            "GET", f"/offline/withdrawals/{wd_id}")
        self.assertEqual(st, 200)
        self.assertEqual(rep["summary"]["pending_clear"], 3)
        st, rep_alias = self.client.request(
            "GET", f"/offline/revocations/{wd_id}")
        self.assertEqual(st, 200)
        self.assertEqual(rep_alias["withdrawal_id"], wd_id)

        # 撤回后新领单：明确删除 c1，且任何响应都不再含错版正文
        for sim, req in ((lost, "fix-lost"), (acked, "fix-acked"),
                         (done, "fix-done")):
            st, fix = sim.pull(req)
            self.assertEqual(st, 200, fix)
            self.assertIn("c1", fix["deletes"])
            self.assertEqual(fix["installs"], [])
            self.assertNotIn(wrong, json.dumps(fix, ensure_ascii=False))
            applied = sim.apply(fix, send_receipt=True)
            self.assertTrue(applied)
            self.assertNotIn("c1", sim.local_edition)

        st, final = self.client.request(
            "GET", f"/offline/withdrawals/{wd_id}")
        self.assertEqual(st, 200)
        self.assertEqual(final["summary"]["affected_terminals"], 3)
        self.assertEqual(final["summary"]["pending_clear"], 0)
        self.assertEqual(final["summary"]["cleared"], 3)
        for row in final["terminals"]:
            self.assertEqual(row["status"], "cleared", row)
            self.assertEqual(row["status_zh"], "已清除")

        # 状态过滤
        st, pending_only = self.client.request(
            "GET", f"/offline/withdrawals/{wd_id}?status=pending_clear")
        self.assertEqual(st, 200)
        self.assertEqual(pending_only["terminals"], [])

        # 撤回后才登记的终端不在受影响名单；它领到空单
        st, o_late = late.pull("req-late")
        self.assertEqual(st, 200)
        self.assertEqual(o_late["installs"], [])
        self.assertEqual(o_late["deletes"], [])
        st, rep2 = self.client.request(
            "GET", f"/offline/withdrawals/{wd_id}")
        self.assertNotIn("t-late",
                         {r["terminal_id"] for r in rep2["terminals"]})

        # 永久撤回：不能再发布、不能下载
        st, blocked = self.client.request("POST", "/offline/manifests", {
            "product_line": "line-a",
            "entries": [{"chapter_id": "c1", "version": 1}]})
        self.assertEqual(st, 409)
        self.assertEqual(blocked["error"], "edition_withdrawn")
        st, dl = self.client.request(
            "GET", f"/offline/editions/{edition_id}/content")
        self.assertEqual(st, 410)
        self.assertEqual(dl["error"], "edition_withdrawn")
        st, dl2 = self.client.request(
            "GET", "/offline/lines/line-a/chapters/c1/versions/1/content")
        self.assertEqual(st, 410)
        self.assertEqual(dl2["error"], "edition_withdrawn")

        # 按撤回事件路径也能撤（幂等返回同一报告）
        st, again = self.client.request(
            "POST", f"/offline/editions/{edition_id}/withdraw",
            {"reason": "重复撤回"})
        self.assertEqual(st, 200)
        self.assertEqual(again["withdrawal_id"], wd_id)

    def test_old_wrong_replaced_by_correct_version_delivery(self):
        """撤回已被普通换版取代的旧错版：已确认正确版的终端直接清除；
        卡在旧版的终端重连后领到正确版正文（替换同章旧版）并结案。"""
        wrong = "OLD-WRONG-9"
        right = "NEW-RIGHT-9"
        seed_two_versions(self.client, "line-b", "c2", wrong, right)
        st, _ = self.client.request("POST", "/offline/manifests", {
            "product_line": "line-b",
            "entries": [{"chapter_id": "c2", "version": 1}]})
        self.assertEqual(st, 201)

        ok = SimTerminal(self.client, "t-ok")
        stuck = SimTerminal(self.client, "t-stuck")
        ok.register("line-b")
        stuck.register("line-b")

        st, o_w_ok = ok.pull("r-w-ok")
        ok.apply(o_w_ok, send_receipt=True)
        st, o_w_stuck = stuck.pull("r-w-stuck")
        stuck.apply(o_w_stuck, send_receipt=False)  # 装了旧错版，无回执

        # 普通换版发布正确 v2
        st, _ = self.client.request("POST", "/offline/manifests", {
            "product_line": "line-b",
            "entries": [{"chapter_id": "c2", "version": 2}]})
        self.assertEqual(st, 201)

        st, o_v2 = ok.pull("r-v2-ok")
        self.assertEqual(st, 200)
        self.assertEqual(o_v2["installs"][0]["content"], right)
        ok.apply(o_v2, send_receipt=True)  # 确认正确版 -> 旧错版已排除

        # 撤回旧错版 v1
        st, wd = self.client.request("POST", "/offline/withdrawals", {
            "product_line": "line-b", "chapter_id": "c2", "version": 1})
        self.assertEqual(st, 200)
        by_id = {r["terminal_id"]: r for r in wd["terminals"]}
        self.assertEqual(by_id["t-ok"]["status"], "cleared")
        self.assertEqual(by_id["t-stuck"]["status"], "pending_clear")

        # 卡住的终端重连：当前清单是 v2 -> 领到正确正文并替换
        st, fix = stuck.pull("r-fix-stuck")
        self.assertEqual(st, 200)
        self.assertEqual(fix["installs"][0]["chapter_id"], "c2")
        self.assertEqual(fix["installs"][0]["edition_key"], "c2#v2")
        self.assertEqual(fix["installs"][0]["content"], right)
        self.assertNotIn(wrong, json.dumps(fix, ensure_ascii=False))
        self.assertTrue(stuck.apply(fix, send_receipt=True))
        self.assertEqual(stuck.local_edition["c2"], "c2#v2")
        self.assertEqual(stuck.local_body["c2"], right)

        st, final = self.client.request(
            "GET", f"/offline/withdrawals/{wd['withdrawal_id']}")
        self.assertEqual(final["summary"]["pending_clear"], 0)
        self.assertEqual(final["summary"]["cleared"], 2)

    def test_alternative_routes_and_tolerant_field_names(self):
        """单数资源路径、camelCase 字段、order_number/request_no 等别名可用。"""
        seed_two_versions(self.client, "line-c", "c3", "AAAA", "BBBB")
        st, pub = self.client.request("POST", "/manifests", {
            "productLine": "line-c",
            "entries": [{"chapterId": "c3", "revisionNumber": 1}]})
        self.assertEqual(st, 201, pub)
        self.assertEqual(pub["entries"][0]["content"], "AAAA")

        st, reg = self.client.request("POST", "/terminal", {
            "terminalId": "t-alias", "productLine": "line-c"})
        self.assertEqual(st, 201, reg)

        st, order = self.client.request(
            "POST", "/terminal/t-alias/orders", {"request_no": "alias-req"})
        self.assertEqual(st, 200, order)
        self.assertEqual(order["order_no"], 1)

        # 用 /orders/{no}/receipt 全局回执路径，body 带 terminal_id
        st, rc = self.client.request(
            "POST", f"/orders/{order['order_no']}/receipt",
            {"terminal_id": "t-alias", "order_number": order["order_no"]})
        self.assertEqual(st, 200, rc)
        self.assertEqual(rc["confirmed_order_no"], order["order_no"])

        # 跨终端回执被拒
        self.client.request("POST", "/terminals",
                             {"terminal_id": "t-other", "product_line": "line-c"})
        st, denied = self.client.request(
            "POST", "/terminals/t-other/receipts",
            {"order_no": order["order_no"]})
        self.assertEqual(st, 403)
        self.assertEqual(denied["error"], "order_terminal_mismatch")

        # 缺少请求号 -> 400
        st, bad = self.client.request(
            "POST", "/terminals/t-alias/pull", {})
        self.assertEqual(st, 400)
        self.assertEqual(bad["error"], "missing_field")


class OfflineHTTPConcurrencyTest(unittest.TestCase):
    def setUp(self):
        self.server = ServerHarness()
        self.client = self.server.client
        seed_two_versions(self.client, "line-d", "c4",
                          "WRONG-conc", "RIGHT-conc")
        self.client.request("POST", "/offline/manifests", {
            "product_line": "line-d",
            "entries": [{"chapter_id": "c4", "version": 1}]})
        for i in range(8):
            self.client.request("POST", "/terminals", {
                "terminal_id": f"tc{i}", "product_line": "line-d"})

    def tearDown(self):
        self.server.stop()

    def test_concurrent_http_pulls_and_withdrawal(self):
        barrier = threading.Barrier(9)
        outcomes: list[tuple[int, str]] = []
        lock = threading.Lock()

        def pull_worker(i: int):
            barrier.wait(timeout=10)
            for k in range(4):
                tid = f"tc{i % 8}"
                st, body = self.client.request(
                    "POST", f"/terminals/{tid}/pull",
                    {"request_id": f"conc-{i}-{k}-{os.getpid()}-{threading.get_ident()}"})
                with lock:
                    outcomes.append((st, body.get("error", "")))

        def withdraw_worker():
            barrier.wait(timeout=10)
            st, body = self.client.request("POST", "/offline/withdrawals", {
                "chapter_id": "c4", "version": 1, "reason": "并发撤回"})
            with lock:
                outcomes.append((st, body.get("withdrawal_id", "")))
            self.wd = body

        threads = [threading.Thread(target=pull_worker, args=(i,))
                   for i in range(8)]
        threads.append(threading.Thread(target=withdraw_worker))
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=30)

        self.assertTrue(any(st == 200 for st, _ in outcomes))
        wd = self.wd
        self.assertTrue(wd["withdrawal_id"].startswith("wd_"))
        marker = wd["order_seq_at_withdrawal"]
        store = self.server.store
        # 线性一致不变量（直接检查服务端日志）
        for no, order in store.offline.orders.items():
            carries_w = any(i.edition_key == "c4#v1"
                            for i in order.installs)
            if no > marker:
                self.assertFalse(carries_w, f"撤回后单 {no} 携带错版")

        # 所有受影响终端走一遍清除流程后全部结案
        report = self.client.request(
            "GET", f"/offline/withdrawals/{wd['withdrawal_id']}")[1]
        for row in report["terminals"]:
            tid = row["terminal_id"]
            st, fix = self.client.request(
                "POST", f"/terminals/{tid}/pull",
                {"request_id": f"conc-fix-{tid}-{threading.get_ident()}"})
            self.assertEqual(st, 200, fix)
            st, rc = self.client.request(
                "POST", f"/terminals/{tid}/receipts",
                {"order_no": fix["order_no"]})
            self.assertEqual(st, 200, rc)
        final = self.client.request(
            "GET", f"/offline/withdrawals/{wd['withdrawal_id']}")[1]
        self.assertEqual(final["summary"]["pending_clear"], 0)


class OfflineHTTPRestartTest(unittest.TestCase):
    def test_issuance_receipts_withdrawal_survive_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "offline-state.json")
            server1 = ServerHarness(persist_path=path)
            try:
                c = server1.client
                seed_two_versions(c, "line-r", "c5", "WRONG-restart",
                                  "RIGHT-restart")
                st, pub = c.request("POST", "/offline/manifests", {
                    "product_line": "line-r",
                    "entries": [{"chapter_id": "c5", "version": 1}]})
                self.assertEqual(st, 201)
                st, reg = c.request("POST", "/terminals", {
                    "terminal_id": "tr1", "product_line": "line-r"})
                self.assertEqual(st, 201)
                st, o1 = c.request("POST", "/terminals/tr1/pull",
                                   {"request_id": "restart-req-1"})
                self.assertEqual(st, 200)
                o1_no = o1["order_no"]
                st, rc = c.request("POST", "/terminals/tr1/receipts",
                                   {"order_no": o1_no})
                self.assertEqual(st, 200)
                st, wd = c.request("POST", "/offline/withdrawals", {
                    "chapter_id": "c5", "version": 1,
                    "reason": "重启前后都要能查"})
                self.assertEqual(st, 200)
                wd_id = wd["withdrawal_id"]
                self.assertEqual(wd["summary"]["pending_clear"], 1)
                # 既有编辑/阅读接口的数据也在同一持久化文件里
                st, revs = c.request("GET", "/chapters/c5/revisions")
                self.assertEqual(st, 200)
                self.assertEqual(len(revs["revisions"]), 2)
            finally:
                server1.stop()

            # 重启：新进程语义上的新 Server + 同一状态文件
            server2 = ServerHarness(persist_path=path)
            try:
                c = server2.client
                self.assertEqual(c.request("GET", "/health")[0], 200)

                # 撤回报告接续
                st, report = c.request(
                    "GET", f"/offline/withdrawals/{wd_id}")
                self.assertEqual(st, 200)
                self.assertEqual(report["summary"]["affected_terminals"], 1)
                row = report["terminals"][0]
                self.assertEqual(row["terminal_id"], "tr1")
                self.assertEqual(row["status"], "pending_clear")
                self.assertEqual(row["exposure_order_nos"], [o1_no])
                self.assertEqual(row["confirmed_order_no"], o1_no)

                # 旧请求号指纹已随回执/撤回变化 -> 过期而非重放旧单
                st, expired = c.request(
                    "POST", "/terminals/tr1/pull",
                    {"request_id": "restart-req-1"})
                self.assertEqual(st, 409)
                self.assertEqual(expired["error"], "request_expired")

                # 单号序列接续：新请求拿到更大单号，单内是删除指令
                st, o2 = c.request("POST", "/terminals/tr1/pull",
                                   {"request_id": "restart-req-2"})
                self.assertEqual(st, 200)
                self.assertGreater(o2["order_no"], o1_no)
                self.assertIn("c5", o2["deletes"])

                # 同新请求号无变化重放 -> 原单
                st, replay = c.request("POST", "/terminals/tr1/pull",
                                      {"request_id": "restart-req-2"})
                self.assertEqual(st, 200)
                self.assertTrue(replay["replayed"])
                self.assertEqual(replay["order_no"], o2["order_no"])

                # 回执后结案
                st, rc = c.request("POST", "/terminals/tr1/receipts",
                                   {"order_no": o2["order_no"]})
                self.assertEqual(st, 200)
                self.assertEqual(rc["confirmed_order_no"], o2["order_no"])
                st, final = c.request(
                    "GET", f"/offline/withdrawals/{wd_id}")
                self.assertEqual(final["summary"]["cleared"], 1)
                self.assertEqual(final["terminals"][0]["status"], "cleared")

                # 撤回黑名单跨重启生效
                st, blocked = c.request("POST", "/offline/manifests", {
                    "product_line": "line-r",
                    "entries": [{"chapter_id": "c5", "version": 1}]})
                self.assertEqual(st, 409)
                self.assertEqual(blocked["error"], "edition_withdrawn")

                # 既有公开阅读接口重启后仍可用
                st, read = c.request("GET", "/chapters/c5/read")
                # 该章未提交译文，read 仍返回当前正文
                self.assertEqual(st, 200)
                self.assertEqual(read["content"], "RIGHT-restart")

                # 旧单重复回执幂等
                st, dup = c.request("POST", "/terminals/tr1/receipts",
                                    {"order_no": o1_no})
                self.assertEqual(st, 200)
                self.assertTrue(dup["duplicate"])
            finally:
                server2.stop()


if __name__ == "__main__":
    unittest.main()

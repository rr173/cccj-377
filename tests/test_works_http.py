"""检修工单 / 设备占用周期的 HTTP 端到端测试：真实端口、并发与重启续接。"""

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


def seed_chapter(client: Client, chapter_id="c-manual", content="初始原文"):
    status, body = client.request("POST", "/chapters", {
        "chapter_id": chapter_id, "title": "检修手册第3章",
        "product_line": "line-field", "content": content})
    assert status == 201, (status, body)
    status, body = client.request(
        "POST", f"/chapters/{chapter_id}/collaboration",
        {"enabled_by": "editor"})
    assert status == 200, (status, body)
    return body["current_revision_id"]


STEP_BODY = [
    {"step_id": "s1", "title": "断电挂牌", "equipment": ["eq-1"]},
    {"step_id": "s2", "title": "接地检查", "depends_on": ["s1"],
     "equipment": ["eq-1", "eq-2"]},
]
CONDITIONS = {"eq-1": "lockout", "eq-2": "grounded"}


class WorksHTTPTest(unittest.TestCase):
    def setUp(self):
        self.server = ServerHarness()
        self.client = self.server.client
        self.rev = seed_chapter(self.client)

    def tearDown(self):
        self.server.stop()

    def create_order(self, **overrides):
        body = {"chapter_id": "c-manual", "revision_id": self.rev,
                "steps": STEP_BODY, "conditions": CONDITIONS,
                "created_by": "bob"}
        body.update(overrides)
        return self.client.request("POST", "/work-orders", body)

    def test_full_lifecycle_over_http(self):
        status, order = self.create_order()
        self.assertEqual(status, 201)
        wo = order["work_order_id"]
        self.assertEqual(order["progress"]["total"], 2)
        self.assertEqual(order["status"], "open")

        # 工单读到的原文就是开单时的版本
        status, read = self.client.request("GET", f"/work-orders/{wo}")
        self.assertEqual(status, 200)
        self.assertEqual(read["content"], "初始原文")

        # 设备查询：条件、阶段、持有工单
        status, eq = self.client.request("GET", "/equipment/eq-1")
        self.assertEqual(status, 200)
        self.assertEqual(eq["active_cycle"]["condition"], "lockout")
        self.assertEqual(eq["active_cycle"]["stage"], "awaiting_ready")
        self.assertEqual(eq["held_by_work_orders"], [wo])

        # 未就绪不能签
        status, err = self.client.request(
            "POST", f"/work-orders/{wo}/steps/s1/sign", {"signer": "alice"})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"], "equipment_not_ready")

        # 值班员确认条件就绪
        status, eq = self.client.request(
            "POST", "/equipment/eq-1/ready", {"confirmed_by": "duty"})
        self.assertEqual(status, 200)
        self.assertEqual(eq["active_cycle"]["stage"], "ready")
        self.client.request(
            "POST", "/equipment/eq-2/ready", {"confirmed_by": "duty"})

        # 前置未签不能签 s2
        status, err = self.client.request(
            "POST", f"/work-orders/{wo}/sign", {"step_id": "s2"})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"], "prerequisite_unsigned")

        status, signed = self.client.request(
            "POST", f"/work-orders/{wo}/steps/s1/sign", {"signer": "alice"})
        self.assertEqual(status, 200)
        self.assertEqual(signed["progress"]["signed"], 1)
        self.assertEqual(signed["signatures"][0]["signer"], "alice")

        # 重复签核
        status, err = self.client.request(
            "POST", f"/work-orders/{wo}/steps/s1/sign", {"signer": "alice"})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"], "step_already_signed")

        status, closed = self.client.request(
            "POST", f"/work-orders/{wo}/steps/s2/sign", {"signer": "bob"})
        self.assertEqual(status, 200)
        self.assertEqual(closed["status"], "closed")
        self.assertEqual(closed["progress"]["signed"], 2)

        status, eq = self.client.request("GET", "/equipment/eq-1")
        self.assertEqual(eq["held_by_work_orders"], [])

        # 交回：先开始、再确认完成
        status, eq = self.client.request(
            "POST", "/equipment/eq-1/handback", {"started_by": "duty"})
        self.assertEqual(status, 200)
        self.assertEqual(eq["active_cycle"]["stage"], "handing_back")
        status, eq = self.client.request(
            "POST", "/equipment/eq-1/handback/complete",
            {"confirmed_by": "duty"})
        self.assertEqual(status, 200)
        self.assertIsNone(eq["active_cycle_id"])

    def test_equipment_stays_paused_during_handback(self):
        status, order = self.create_order(
            steps=[{"step_id": "s1", "equipment": ["eq-1"]}],
            conditions={"eq-1": "lockout"})
        self.assertEqual(status, 201)
        wo = order["work_order_id"]
        status, _ = self.client.request(
            "POST", f"/work-orders/{wo}/stop", {"reason": "临时停工"})
        self.assertEqual(status, 200)
        status, _ = self.client.request("POST", "/equipment/eq-1/handback",
                                        {})
        self.assertEqual(status, 200)
        status, err = self.create_order(
            steps=[{"step_id": "x", "equipment": ["eq-1"]}],
            conditions={"eq-1": "lockout"})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"], "equipment_handing_back")

    def test_validation_errors_are_precise(self):
        status, err = self.create_order(steps=[
            {"step_id": "a", "depends_on": ["b"]},
            {"step_id": "b", "depends_on": ["a"]}])
        self.assertEqual(status, 409)
        self.assertEqual(err["error"], "dependency_cycle")
        status, err = self.create_order(steps=[
            {"step_id": "a", "depends_on": ["ghost"]}])
        self.assertEqual(status, 400)
        self.assertEqual(err["error"], "unknown_prerequisite")
        status, err = self.create_order(conditions={"eq-1": "lockout"})
        self.assertEqual(status, 400)
        self.assertEqual(err["error"], "missing_equipment_condition")
        status, err = self.create_order(conditions={
            "eq-1": "lockout", "eq-2": "isolated"})
        # eq-2 条件与步骤里写的一致即可；这里条件本身合法，但下一张单
        # 会与已有周期冲突
        self.assertEqual(status, 201)

    def test_conditional_conflict_rejects_whole_order(self):
        status, first = self.create_order()
        self.assertEqual(status, 201)
        status, err = self.create_order(
            steps=[{"step_id": "x", "equipment": ["eq-1", "eq-3"]}],
            conditions={"eq-1": "isolated", "eq-3": "new"})
        self.assertEqual(status, 409)
        self.assertEqual(err["error"], "equipment_condition_conflict")
        status, _ = self.client.request("GET", "/equipment/eq-3")
        self.assertEqual(status, 404)
        status, eq = self.client.request("GET", "/equipment/eq-1")
        self.assertEqual(eq["held_by_work_orders"],
                         [first["work_order_id"]])

    def test_handback_races_with_new_orders(self):
        """开始交回与开单竞争：先取得占用则不能开始交回，
        先进入交回则不能取得占用。"""
        for _ in range(20):
            self.client.request("POST", "/equipment", {"equipment_id": "eq-r"})
            # 一张不依赖其他设备的工单先占住 eq-r，再并发交回
            status, order = self.create_order(
                steps=[{"step_id": "s1", "equipment": ["eq-r"]}],
                conditions={"eq-r": "lockout"})
            self.assertEqual(status, 201)
            # 结清占用：停工
            self.client.request("POST",
                                f"/work-orders/{order['work_order_id']}/stop",
                                {})
            results = []

            def handback():
                results.append(("handback", self.client.request(
                    "POST", "/equipment/eq-r/handback", {})))

            def new_order():
                results.append(("order", self.create_order(
                    steps=[{"step_id": "s1", "equipment": ["eq-r"]}],
                    conditions={"eq-r": "lockout"})))

            threads = [threading.Thread(target=handback),
                       threading.Thread(target=new_order)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            handback_result = [r for kind, r in results
                               if kind == "handback"][0]
            order_result = [r for kind, r in results
                            if kind == "order"][0]
            # 两者至少一个成功；如果开单先成功，交回必须被拒
            if order_result[0] == 201:
                self.assertEqual(handback_result[0], 409)
                self.assertEqual(handback_result[1]["error"],
                                 "equipment_in_use")
            else:
                self.assertEqual(order_result[0], 409)
                self.assertEqual(handback_result[0], 200)
            # 清理：结束本轮周期
            status, eq = self.client.request("GET", "/equipment/eq-r")
            if eq["active_cycle"] is not None:
                cycle = eq["active_cycle"]["cycle_id"]
                self.client.request("POST", "/equipment/eq-r/handback", {})
                self.client.request("POST", "/equipment/eq-r/handback/complete",
                                    {"cycle_id": cycle})

    def test_concurrent_sign_only_one_wins(self):
        status, order = self.create_order()
        self.assertEqual(status, 201)
        self.client.request("POST", "/equipment/eq-1/ready", {})
        self.client.request("POST", "/equipment/eq-2/ready", {})
        wo = order["work_order_id"]

        def sign(i):
            return self.client.request(
                "POST", f"/work-orders/{wo}/steps/s1/sign",
                {"signer": f"tech-{i}"})

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(sign, range(8)))
        ok = [r for r in results if r[0] == 200]
        rejected = [r for r in results if r[0] == 409]
        self.assertEqual(len(ok), 1)
        self.assertEqual(len(rejected), 7)
        status, body = self.client.request("GET", f"/work-orders/{wo}")
        self.assertEqual(body["progress"]["signed"], 1)


class WorksRestartTest(unittest.TestCase):
    def test_work_orders_and_cycles_survive_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "state.json")
            server = ServerHarness(persist_path=path)
            client = server.client
            try:
                rev = seed_chapter(client)
                status, order = client.request("POST", "/work-orders", {
                    "chapter_id": "c-manual", "revision_id": rev,
                    "steps": STEP_BODY, "conditions": CONDITIONS,
                    "created_by": "bob"})
                self.assertEqual(status, 201)
                wo = order["work_order_id"]
                cycle1 = client.request(
                    "GET", "/equipment/eq-1")[1]["active_cycle_id"]
                client.request("POST", "/equipment/eq-1/ready",
                               {"confirmed_by": "duty"})
                client.request("POST", f"/work-orders/{wo}/steps/s1/sign",
                               {"signer": "alice"})
            finally:
                server.stop()

            restarted = ServerHarness(persist_path=path)
            try:
                client = restarted.client
                status, body = client.request("GET", f"/work-orders/{wo}")
                self.assertEqual(status, 200)
                self.assertEqual(body["content"], "初始原文")
                self.assertEqual(body["progress"]["signed"], 1)
                self.assertEqual(body["signatures"][0]["signer"], "alice")
                eq = client.request("GET", "/equipment/eq-1")[1]
                self.assertEqual(eq["active_cycle_id"], cycle1)
                self.assertEqual(eq["active_cycle"]["stage"], "ready")
                self.assertEqual(eq["held_by_work_orders"], [wo])

                # 重启后继续就绪、签核、交回
                client.request("POST", "/equipment/eq-2/ready",
                               {"confirmed_by": "duty"})
                status, closed = client.request(
                    "POST", f"/work-orders/{wo}/steps/s2/sign",
                    {"signer": "bob"})
                self.assertEqual(status, 200)
                self.assertEqual(closed["status"], "closed")
                status, eq = client.request(
                    "POST", "/equipment/eq-1/handback",
                    {"cycle_id": cycle1, "started_by": "duty"})
                self.assertEqual(status, 200)
                status, eq = client.request(
                    "POST", f"/cycles/{cycle1}/handback/complete",
                    {"confirmed_by": "duty"})
                self.assertEqual(status, 200)
                self.assertIsNone(eq["active_cycle_id"])
            finally:
                restarted.stop()


if __name__ == "__main__":
    unittest.main()

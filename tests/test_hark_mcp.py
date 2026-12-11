"""hark_mcp 测试：JSON-RPC、鉴权、全流程、租约回收、去重。"""
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hark_mcp.server import TaskQueue, make_handler  # noqa: E402

MCP_SECRET = "test-mcp-secret-0123456789abcdef"
INTERNAL_SECRET = "test-internal-secret-fedcba9876543210"


class Client:
    def __init__(self, tmp_path, lease_secs=600):
        self.queue = TaskQueue(str(Path(tmp_path) / "q.db"), lease_secs=lease_secs)
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(self.queue, MCP_SECRET, INTERNAL_SECRET))
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def request(self, method, path, body=None, headers=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.port, path), data=data, method=method,
            headers={"Content-Type": "application/json", **(headers or {})})
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            raw = e.read()
            return e.code, json.loads(raw) if raw else None

    def rpc(self, method, params=None, msg_id=1, secret=MCP_SECRET):
        body = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if msg_id is not None:
            body["id"] = msg_id
        return self.request("POST", "/mcp/" + secret, body)

    def tool(self, name, arguments=None):
        status, payload = self.rpc(
            "tools/call", {"name": name, "arguments": arguments or {}})
        assert status == 200, payload
        return payload["result"]["structuredContent"], payload["result"]["isError"]

    def enqueue(self, text="Hark，查一下", client_key=None, **kw):
        return self.request(
            "POST", "/internal/enqueue",
            {"text": text, "client_key": client_key, **kw},
            {"X-Internal-Secret": INTERNAL_SECRET})


def test_jsonrpc_methods(tmp_path):
    c = Client(tmp_path)
    try:
        status, payload = c.rpc("initialize", {"protocolVersion": "2025-03-26"})
        assert status == 200
        assert payload["result"]["protocolVersion"] == "2025-03-26"
        assert payload["result"]["serverInfo"]["name"] == "wechat-ilinkbot-hark"

        status, payload = c.rpc("notifications/initialized", msg_id=None)
        assert status == 202 and payload is None

        status, payload = c.rpc("ping")
        assert status == 200 and payload["result"] == {}

        status, payload = c.rpc("tools/list")
        names = [t["name"] for t in payload["result"]["tools"]]
        assert names == ["hark_claim_tasks", "hark_submit_reply", "hark_heartbeat"]

        status, payload = c.rpc("no/such-method")
        assert payload["error"]["code"] == -32601

        result, is_error = c.tool("hark_heartbeat")
        assert not is_error and result["ok"] and result["pending"] == 0

        result, is_error = c.tool("unknown_tool")
        assert is_error
    finally:
        c.close()


def test_wrong_secret_404(tmp_path):
    c = Client(tmp_path)
    try:
        status, _ = c.rpc("ping", secret="wrong-secret")
        assert status == 404
        status, _ = c.request("GET", "/mcp/wrong-secret")
        assert status == 404
        status, _ = c.request("POST", "/mcp/", {"jsonrpc": "2.0", "id": 1,
                                                  "method": "ping"})
        assert status == 404
    finally:
        c.close()


def test_internal_auth(tmp_path):
    c = Client(tmp_path)
    try:
        for path, method in [("/internal/enqueue", "POST"),
                             ("/internal/replies", "GET"),
                             ("/internal/status", "GET")]:
            body = {"text": "x"} if method == "POST" else None
            status, _ = c.request(method, path, body)
            assert status == 401, path
            # URL secret 不能当内部 secret
            status, _ = c.request(method, path, body,
                                  {"X-Internal-Secret": MCP_SECRET})
            assert status == 401, path
        status, payload = c.request("GET", "/internal/status",
                                    headers={"X-Internal-Secret": INTERNAL_SECRET})
        assert status == 200 and payload["pending"] == 0
    finally:
        c.close()


def test_full_flow(tmp_path):
    c = Client(tmp_path)
    try:
        status, payload = c.enqueue(client_key="msg-1", quoted_text="【Hark】旧回复")
        assert status == 201 and payload["created"]
        task_id = payload["task_id"]

        result, is_error = c.tool("hark_claim_tasks", {"limit": 5})
        assert not is_error and result["count"] == 1
        task = result["tasks"][0]
        assert task["task_id"] == task_id
        assert task["text"] == "Hark，查一下"
        assert task["quoted_text"] == "【Hark】旧回复"

        result, _ = c.tool("hark_heartbeat")
        assert result["pending"] == 0 and result["processing"] == 1

        result, is_error = c.tool("hark_submit_reply",
                                  {"task_id": task_id, "reply": "查好了"})
        assert not is_error and result["ok"]

        status, payload = c.request("GET", "/internal/replies",
                                    headers={"X-Internal-Secret": INTERNAL_SECRET})
        assert status == 200 and len(payload["replies"]) == 1
        assert payload["replies"][0]["reply"] == "查好了"
        assert payload["replies"][0]["client_key"] == "msg-1"

        status, payload = c.request("GET", "/internal/replies",
                                    headers={"X-Internal-Secret": INTERNAL_SECRET})
        assert payload["replies"] == []

        status, payload = c.request("GET", "/internal/status",
                                    headers={"X-Internal-Secret": INTERNAL_SECRET})
        assert payload["delivered"] == 1 and payload["pending"] == 0
        assert payload["hark_last_heartbeat"] is not None
    finally:
        c.close()


def test_client_key_dedupe(tmp_path):
    c = Client(tmp_path)
    try:
        s1, p1 = c.enqueue(client_key="dup-1")
        s2, p2 = c.enqueue(client_key="dup-1")
        assert s1 == 201 and p1["created"]
        assert s2 == 200 and not p2["created"]
        assert p1["task_id"] == p2["task_id"]
        result, _ = c.tool("hark_claim_tasks")
        assert result["count"] == 1
    finally:
        c.close()


def test_lease_expiry_reclaim(tmp_path):
    c = Client(tmp_path, lease_secs=1)
    try:
        c.enqueue(client_key="lease-1")
        result, _ = c.tool("hark_claim_tasks")
        assert result["count"] == 1
        result, _ = c.tool("hark_claim_tasks")
        assert result["count"] == 0
        time.sleep(1.2)
        result, _ = c.tool("hark_claim_tasks")
        assert result["count"] == 1
    finally:
        c.close()


def test_submit_unknown_task(tmp_path):
    c = Client(tmp_path)
    try:
        result, is_error = c.tool("hark_submit_reply",
                                  {"task_id": "nope", "reply": "x"})
        assert is_error and not result["ok"]
    finally:
        c.close()

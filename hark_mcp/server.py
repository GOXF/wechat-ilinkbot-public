#!/usr/bin/env python3
"""Hark MCP 接入服务（标准库零依赖）。

Hark 只能填 MCP URL、不能填 token/请求头，所以鉴权靠 URL 路径里的长随机密钥：
    POST /mcp/<HARK_MCP_SECRET>          MCP Streamable HTTP（JSON-RPC 2.0）
Muse 分发层走内部 API，请求头 X-Internal-Secret 鉴权（与 URL secret 不同）：
    POST /internal/enqueue               入队 Hark 任务（client_key 幂等去重）
    GET  /internal/replies               取已完成回复并标记已取
    GET  /internal/status                队列状态

配置走环境变量：HARK_MCP_SECRET、HARK_INTERNAL_SECRET（必填）、
HARK_MCP_HOST（默认 127.0.0.1）、HARK_MCP_PORT（默认 18766）、
HARK_MCP_DB（默认 hark_mcp.db）、HARK_MCP_LEASE_SECS（默认 600）。
secret 永不写进代码/仓库；生成方式见 README。
"""
from __future__ import annotations

import hmac
import json
import os
import sqlite3
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

PROTOCOL_VERSION = "2025-03-26"
SERVER_INFO = {"name": "wechat-ilinkbot-hark", "version": "0.1.0"}

TOOLS = [
    {
        "name": "hark_claim_tasks",
        "description": "领取待处理的微信任务（用户在微信里点名 Hark 的消息）。"
                       "领后任务进入 processing 并带租约，超时未交回复会自动回到待办。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 20,
                          "description": "最多领几条，默认 5"},
            },
        },
    },
    {
        "name": "hark_submit_reply",
        "description": "提交某个任务的回复。回复会被带【Hark】前缀发回微信。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "hark_claim_tasks 返回的任务 id"},
                "reply": {"type": "string", "description": "回复正文（不用带【Hark】前缀）"},
            },
            "required": ["task_id", "reply"],
        },
    },
    {
        "name": "hark_heartbeat",
        "description": "报活，返回当前待办任务数。",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class TaskQueue:
    """SQLite 队列：pending -> processing(租约) -> done -> delivered。"""

    def __init__(self, db_path: str, lease_secs: int = 600):
        self.db_path = db_path
        self.lease_secs = lease_secs
        self._lock = threading.Lock()
        parent = Path(db_path).expanduser().parent
        if str(parent):
            parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute(
                """CREATE TABLE IF NOT EXISTS tasks(
                    id TEXT PRIMARY KEY,
                    client_key TEXT UNIQUE,
                    text TEXT NOT NULL,
                    quoted_text TEXT,
                    quoted_kind TEXT,
                    context TEXT,
                    status TEXT NOT NULL DEFAULT 'pending',
                    reply TEXT,
                    created_at REAL NOT NULL,
                    claimed_at REAL,
                    lease_until REAL,
                    completed_at REAL,
                    delivered_at REAL
                )""")
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT)")

    def enqueue(self, text, client_key=None, quoted_text=None,
                quoted_kind=None, context=None):
        """入队；client_key 相同则去重，返回 (task_id, 是否新建)。"""
        with self._lock:
            if client_key:
                row = self._conn.execute(
                    "SELECT id FROM tasks WHERE client_key=?", (client_key,)).fetchone()
                if row:
                    return row["id"], False
            task_id = uuid.uuid4().hex
            with self._conn:
                self._conn.execute(
                    "INSERT INTO tasks(id, client_key, text, quoted_text, quoted_kind,"
                    " context, status, created_at) VALUES(?,?,?,?,?,?, 'pending', ?)",
                    (task_id, client_key, text, quoted_text, quoted_kind,
                     json.dumps(context, ensure_ascii=False) if context else None,
                     time.time()))
            return task_id, True

    def take_replies(self):
        """取 done 的回复并标记 delivered（只取一次）。"""
        now = time.time()
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, client_key, text, reply, completed_at FROM tasks"
                " WHERE status='done' ORDER BY completed_at").fetchall()
            with self._conn:
                self._conn.execute(
                    "UPDATE tasks SET status='delivered', delivered_at=?"
                    " WHERE status='done'", (now,))
        return [{"task_id": r["id"], "client_key": r["client_key"], "text": r["text"],
                 "reply": r["reply"], "completed_at": r["completed_at"]} for r in rows]

    def status(self):
        self._reclaim_expired()
        with self._lock:
            counts = {r["status"]: r["n"] for r in self._conn.execute(
                "SELECT status, COUNT(*) n FROM tasks GROUP BY status")}
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key='hark_last_heartbeat'").fetchone()
        return {
            "pending": counts.get("pending", 0),
            "processing": counts.get("processing", 0),
            "done": counts.get("done", 0),
            "delivered": counts.get("delivered", 0),
            "hark_last_heartbeat": float(row["value"]) if row else None,
        }

    def _reclaim_expired(self):
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE tasks SET status='pending', claimed_at=NULL, lease_until=NULL"
                " WHERE status='processing' AND lease_until IS NOT NULL AND lease_until < ?",
                (time.time(),))

    def claim(self, limit=5):
        limit = max(1, min(int(limit or 5), 20))
        self._reclaim_expired()
        now = time.time()
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, text, quoted_text, quoted_kind, context, created_at"
                " FROM tasks WHERE status='pending' ORDER BY created_at LIMIT ?",
                (limit,)).fetchall()
            with self._conn:
                for r in rows:
                    self._conn.execute(
                        "UPDATE tasks SET status='processing', claimed_at=?, lease_until=?"
                        " WHERE id=? AND status='pending'",
                        (now, now + self.lease_secs, r["id"]))
        tasks = []
        for r in rows:
            task = {"task_id": r["id"], "text": r["text"],
                    "created_at": r["created_at"],
                    "lease_until": now + self.lease_secs}
            if r["quoted_text"]:
                task["quoted_text"] = r["quoted_text"]
            if r["quoted_kind"]:
                task["quoted_kind"] = r["quoted_kind"]
            if r["context"]:
                try:
                    task["context"] = json.loads(r["context"])
                except ValueError:
                    pass
            tasks.append(task)
        return tasks

    def submit_reply(self, task_id, reply):
        with self._lock, self._conn:
            cur = self._conn.execute(
                "UPDATE tasks SET status='done', reply=?, completed_at=?"
                " WHERE id=? AND status IN ('processing','pending')",
                (reply, time.time(), task_id))
            return cur.rowcount > 0

    def heartbeat(self):
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO meta(key, value) VALUES('hark_last_heartbeat', ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(time.time()),))
        st = self.status()
        return {"ok": True, "pending": st["pending"], "processing": st["processing"]}


def _tool_result(payload, is_error=False):
    return {
        "content": [{"type": "text",
                     "text": json.dumps(payload, ensure_ascii=False)}],
        "structuredContent": payload,
        "isError": is_error,
    }


def handle_jsonrpc(queue, msg):
    """处理一条 JSON-RPC 消息；通知返回 None。"""
    method = msg.get("method", "")
    msg_id = msg.get("id")
    params = msg.get("params") or {}

    def result(value):
        return {"jsonrpc": "2.0", "id": msg_id, "result": value}

    def error(code, message):
        return {"jsonrpc": "2.0", "id": msg_id,
                "error": {"code": code, "message": message}}

    if method == "initialize":
        return result({
            "protocolVersion": params.get("protocolVersion") or PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": SERVER_INFO,
        })
    if method.startswith("notifications/"):
        return None
    if method == "ping":
        return result({})
    if method == "tools/list":
        return result({"tools": TOOLS})
    if method == "tools/call":
        name = params.get("name", "")
        args = params.get("arguments") or {}
        if name == "hark_claim_tasks":
            tasks = queue.claim(args.get("limit", 5))
            return result(_tool_result({"tasks": tasks, "count": len(tasks)}))
        if name == "hark_submit_reply":
            task_id = str(args.get("task_id", ""))
            reply = str(args.get("reply", ""))
            if not task_id or not reply:
                return result(_tool_result(
                    {"ok": False, "error": "task_id 和 reply 必填"}, is_error=True))
            ok = queue.submit_reply(task_id, reply)
            payload = {"ok": ok, "task_id": task_id}
            if not ok:
                payload["error"] = "任务不存在或已完成"
            return result(_tool_result(payload, is_error=not ok))
        if name == "hark_heartbeat":
            return result(_tool_result(queue.heartbeat()))
        return result(_tool_result(
            {"ok": False, "error": "未知工具 " + name}, is_error=True))
    if msg_id is None:
        return None
    return error(-32601, "method not found: " + method)


def make_handler(queue, mcp_secret, internal_secret):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):
            pass  # 不打日志，避免 secret 进日志

        def _send_json(self, code, payload):
            body = json.dumps(payload, ensure_ascii=False).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_empty(self, code):
            self.send_response(code)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _read_json(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            return json.loads(raw.decode() or "null")

        def _mcp_authorized(self, path):
            prefix = "/mcp/"
            if not path.startswith(prefix):
                return False
            given = path[len(prefix):].strip("/")
            return bool(given) and hmac.compare_digest(given, mcp_secret)

        def _internal_authorized(self):
            given = self.headers.get("X-Internal-Secret") or ""
            return bool(given) and hmac.compare_digest(given, internal_secret)

        def do_GET(self):
            path = urlparse(self.path).path
            if path.startswith("/mcp/"):
                if not self._mcp_authorized(path):
                    return self._send_json(404, {"error": "not found"})
                return self._send_json(405, {"error": "method not allowed"})
            if path in ("/internal/replies", "/internal/status"):
                if not self._internal_authorized():
                    return self._send_json(401, {"error": "unauthorized"})
                if path == "/internal/replies":
                    return self._send_json(200, {"replies": queue.take_replies()})
                return self._send_json(200, queue.status())
            return self._send_json(404, {"error": "not found"})

        def do_POST(self):
            path = urlparse(self.path).path
            if path.startswith("/mcp/"):
                if not self._mcp_authorized(path):
                    return self._send_json(404, {"error": "not found"})
                try:
                    payload = self._read_json()
                except (ValueError, UnicodeDecodeError):
                    return self._send_json(400, {
                        "jsonrpc": "2.0", "id": None,
                        "error": {"code": -32700, "message": "parse error"}})
                if isinstance(payload, list):
                    responses = [r for r in
                                 (handle_jsonrpc(queue, m) for m in payload
                                  if isinstance(m, dict)) if r is not None]
                    if not responses:
                        return self._send_empty(202)
                    return self._send_json(200, responses)
                if not isinstance(payload, dict):
                    return self._send_json(400, {
                        "jsonrpc": "2.0", "id": None,
                        "error": {"code": -32600, "message": "invalid request"}})
                response = handle_jsonrpc(queue, payload)
                if response is None:
                    return self._send_empty(202)
                return self._send_json(200, response)
            if path == "/internal/enqueue":
                if not self._internal_authorized():
                    return self._send_json(401, {"error": "unauthorized"})
                try:
                    body = self._read_json() or {}
                except (ValueError, UnicodeDecodeError):
                    return self._send_json(400, {"error": "invalid json"})
                text = str(body.get("text", "")).strip()
                if not text:
                    return self._send_json(400, {"error": "text 必填"})
                ctx = body.get("context")
                task_id, created = queue.enqueue(
                    text,
                    client_key=body.get("client_key") or None,
                    quoted_text=body.get("quoted_text") or None,
                    quoted_kind=body.get("quoted_kind") or None,
                    context=ctx if isinstance(ctx, dict) else None)
                return self._send_json(201 if created else 200,
                                       {"task_id": task_id, "created": created})
            return self._send_json(404, {"error": "not found"})

    return Handler


def main():
    mcp_secret = os.environ.get("HARK_MCP_SECRET", "")
    internal_secret = os.environ.get("HARK_INTERNAL_SECRET", "")
    if not mcp_secret or not internal_secret:
        print("HARK_MCP_SECRET 与 HARK_INTERNAL_SECRET 必须设置（环境变量）",
              file=sys.stderr)
        return 2
    if hmac.compare_digest(mcp_secret, internal_secret):
        print("两个 secret 不能相同", file=sys.stderr)
        return 2
    host = os.environ.get("HARK_MCP_HOST", "127.0.0.1")
    port = int(os.environ.get("HARK_MCP_PORT", "18766"))
    db_path = os.path.expanduser(os.environ.get("HARK_MCP_DB", "hark_mcp.db"))
    lease = int(os.environ.get("HARK_MCP_LEASE_SECS", "600"))
    queue = TaskQueue(db_path, lease_secs=lease)
    server = ThreadingHTTPServer((host, port),
                                 make_handler(queue, mcp_secret, internal_secret))
    print("hark-mcp listening on %s:%d db=%s" % (host, port, db_path), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

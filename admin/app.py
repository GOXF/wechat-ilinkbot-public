#!/usr/bin/env python3
"""wechat-ilinkbot 管理界面一期（只读）。

Python 标准库 http.server，零依赖。默认只绑 127.0.0.1。
绝不输出 session token、context_token、完整 owner id 或任何密钥：
session 只读 login_at 与 token 是否存在，owner id 只留尾 4 位。
"""
from __future__ import annotations

import argparse
import html
import json
import os
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DEFAULT_DATA_DIR = Path.home() / "workspace/projects/wechat-ilinkbot/data"
DEFAULT_HOOK_STATE = Path.home() / "hooks/state"
DEFAULT_HOOK_LOG = Path.home() / "hooks/logs/wechat-ilinkbot.jsonl"
DEFAULT_PORT = 18765


def mask_id(value):
    """脱敏 id：只留尾 4 位（@ 前部分），其余打码。"""
    if not value:
        return "—"
    local = str(value).split("@", 1)[0]
    if len(local) <= 4:
        return "****"
    return "****" + local[-4:]


def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return None


def _fmt_ts(ts):
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return "—"


def _age_secs(path):
    try:
        return max(0.0, time.time() - Path(path).stat().st_mtime)
    except Exception:
        return None


def parse_audit(path, limit=50):
    """解析 send_audit.jsonl，输出脱敏记录（不含完整收件人 id）。"""
    records = []
    try:
        lines = Path(path).read_text(encoding="utf-8").strip().splitlines()
    except Exception:
        return records
    for line in lines[-limit:]:
        try:
            raw = json.loads(line)
        except Exception:
            continue
        records.append({
            "time": _fmt_ts(raw.get("ts")),
            "ts": raw.get("ts"),
            "direction": raw.get("direction", "send"),
            "to_masked": mask_id(raw.get("to")),
            "result": raw.get("result", "unknown"),
            "attempt": raw.get("attempt"),
            "elapsed_ms": raw.get("elapsed_ms"),
        })
    records.reverse()
    return records


def today_counts(records_all):
    today = datetime.now().date()
    sent = failed = 0
    for r in records_all:
        try:
            d = datetime.fromtimestamp(float(r["ts"])).date()
        except Exception:
            continue
        if d != today:
            continue
        if r.get("result") in ("ok", "no_echo"):  # no_echo=已发出未等回声
            sent += 1
        else:
            failed += 1
    return {"sent": sent, "failed": failed}


def parse_hook_log(path, limit=30):
    """hook 日志尾部，只取时间/结果/原因/耗时，不带 stdout 原文。"""
    entries = []
    try:
        lines = Path(path).read_text(encoding="utf-8").strip().splitlines()
    except Exception:
        return entries
    for line in lines[-limit:]:
        try:
            raw = json.loads(line)
        except Exception:
            continue
        started = raw.get("started_at_ms")
        entries.append({
            "time": _fmt_ts(started / 1000) if started else "—",
            "outcome": raw.get("outcome", "unknown"),
            "reason": raw.get("reason", ""),
            "duration_ms": raw.get("duration_ms"),
        })
    entries.reverse()
    return entries


def _queue_count(path):
    data = _read_json(path)
    if isinstance(data, list):
        return len(data)
    if isinstance(data, dict):
        for key in ("msgs", "messages", "items"):
            if isinstance(data.get(key), list):
                return len(data[key])
        return 1 if data else 0
    return 0


def load_overview(data_dir, hook_state, hook_log):
    data_dir, hook_state = Path(data_dir), Path(hook_state)
    owner = _read_json(data_dir / "owner.json") or {}
    owner_ids = owner.get("owner_ids") or (
        [owner["owner_id"]] if owner.get("owner_id") else [])
    session = _read_json(data_dir / "session.json") or {}
    contacts = _read_json(data_dir / "contacts.json") or {}
    audit_all = parse_audit(data_dir / "send_audit.jsonl", limit=10000)
    hook_entries = parse_hook_log(hook_log)
    heartbeat_age = _age_secs(hook_state / "ilink-heartbeat")
    logged_in = bool(session.get("bot_token"))  # 只判存在，不输出值
    return {
        "bridge": {
            "logged_in": logged_in,
            "token_status": "已登录" if logged_in else "未登录/需扫码",
            "login_at": _fmt_ts(session.get("login_at"))
            if session.get("login_at") else "—",
            "hook_heartbeat_age_secs":
                round(heartbeat_age) if heartbeat_age is not None else None,
            "hook_alive": heartbeat_age is not None and heartbeat_age < 120,
            "warm": (hook_state / "ilink-warm.json").exists(),
            "last_hook": hook_entries[0] if hook_entries else None,
        },
        "queue": {
            "pending": _queue_count(hook_state / "ilink-pending.json"),
            "processing": _queue_count(hook_state / "ilink-processing.json"),
        },
        "today": today_counts(audit_all),
        "binding": {
            "owner_count": len(owner_ids),
            "owners_masked": [mask_id(o) for o in owner_ids],
            "contacts_count": len(contacts) if isinstance(contacts, dict) else 0,
        },
        "backends": [
            {"name": "Muse", "prefix": "【Muse】", "status": "已接通"},
            {"name": "Hark", "prefix": "【Hark】", "status": "stub（账号待补充）"},
            {"name": "Grok", "prefix": "【Grok】", "status": "stub（webhook 待配置）"},
        ],
        "recent_sends": audit_all[:20],
        "hook_logs": hook_entries,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


def render_html(ov):
    e = html.escape
    b, q, t, bind = ov["bridge"], ov["queue"], ov["today"], ov["binding"]
    alive = "🟢 运行中" if b["hook_alive"] else "🔴 心跳超时"
    sends = "".join(
        "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
            e(r["time"]), e(str(r["direction"])), e(r["to_masked"]),
            e(str(r["result"])), e(str(r["elapsed_ms"] or "—")))
        for r in ov["recent_sends"]) or "<tr><td colspan=5>暂无记录</td></tr>"
    logs = "".join(
        "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
            e(r["time"]), e(str(r["outcome"])), e(str(r["reason"])),
            e(str(r["duration_ms"] or "—")))
        for r in ov["hook_logs"]) or "<tr><td colspan=4>暂无日志</td></tr>"
    backends = "".join(
        "<tr><td>%s</td><td>%s</td><td>%s</td></tr>" % (
            e(x["prefix"]), e(x["name"]), e(x["status"]))
        for x in ov["backends"])
    return """<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="15">
<title>wechat-ilinkbot 管理界面</title>
<style>body{font-family:system-ui,sans-serif;margin:24px;max-width:960px}
table{border-collapse:collapse;width:100%%;margin:8px 0 24px}
td,th{border:1px solid #ccc;padding:6px 10px;text-align:left;font-size:14px}
.card{display:inline-block;border:1px solid #ccc;border-radius:8px;
padding:12px 18px;margin:0 10px 10px 0}
.card b{font-size:22px;display:block}</style></head><body>
<h1>wechat-ilinkbot 管理界面（一期·只读）</h1>
<p>更新于 %s，每 15 秒自动刷新</p>
<div class="card">桥状态<b>%s</b></div>
<div class="card">微信登录<b>%s</b>上次扫码 %s</div>
<div class="card">队列<b>%s 待处理 / %s 处理中</b></div>
<div class="card">今日发送<b>%s 成功 / %s 失败</b></div>
<h2>微信绑定</h2>
<p>Owner 白名单 %s 个：%s；联系人缓存 %s 个。完整 id 与凭据不在此展示。</p>
<h2>后端状态</h2><table><tr><th>前缀</th><th>后端</th><th>状态</th></tr>%s</table>
<h2>最近发送记录</h2>
<table><tr><th>时间</th><th>方向</th><th>收件人（脱敏）</th><th>结果</th>
<th>耗时 ms</th></tr>%s</table>
<h2>运行日志（hook 尾部）</h2>
<table><tr><th>时间</th><th>结果</th><th>原因</th><th>耗时 ms</th></tr>%s</table>
</body></html>""" % (
        e(ov["generated_at"]), alive, e(b["token_status"]), e(b["login_at"]),
        q["pending"], q["processing"], t["sent"], t["failed"],
        bind["owner_count"],
        e(", ".join(bind["owners_masked"]) or "无"),
        bind["contacts_count"], backends, sends, logs)


def make_handler(data_dir, hook_state, hook_log):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, body, content_type):
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            ov = load_overview(data_dir, hook_state, hook_log)
            if self.path in ("/", "/index.html"):
                self._send(render_html(ov).encode(),
                           "text/html; charset=utf-8")
            elif self.path == "/api/overview":
                self._send(json.dumps(ov, ensure_ascii=False).encode(),
                           "application/json; charset=utf-8")
            elif self.path == "/healthz":
                self._send(b"ok", "text/plain")
            else:
                self.send_response(404)
                self.end_headers()

        def log_message(self, *args):
            pass

    return Handler


def main():
    ap = argparse.ArgumentParser(description="wechat-ilinkbot 管理界面一期（只读）")
    ap.add_argument("--host", default=os.environ.get("ADMIN_HOST", "127.0.0.1"))
    ap.add_argument("--port", type=int,
                    default=int(os.environ.get("ADMIN_PORT", DEFAULT_PORT)))
    ap.add_argument("--data-dir", type=Path,
                    default=Path(os.environ.get("ILINK_DATA_DIR",
                                                 DEFAULT_DATA_DIR)))
    ap.add_argument("--hook-state", type=Path, default=DEFAULT_HOOK_STATE)
    ap.add_argument("--hook-log", type=Path, default=DEFAULT_HOOK_LOG)
    args = ap.parse_args()
    server = ThreadingHTTPServer(
        (args.host, args.port),
        make_handler(args.data_dir, args.hook_state, args.hook_log))
    print("管理界面: http://%s:%s/ （只读，Ctrl+C 退出）"
          % (args.host, args.port))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()

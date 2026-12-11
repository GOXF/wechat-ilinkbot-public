// Hark MCP 接入服务（Cloudflare Worker 版，首选对接方式）。
// Hark 只能填 MCP URL，所以鉴权靠 URL 路径里的长随机密钥：
// POST /mcp/<HARK_MCP_SECRET> MCP Streamable HTTP（JSON-RPC 2.0）
// Muse 分发层走内部 API，请求头 X-Internal-Secret 鉴权：
// POST /internal/enqueue 入队（client_key 幂等去重）
// GET /internal/replies 取已完成回复并标记 delivered
// GET /internal/status 队列状态
// 队列存 KV（绑定名 HARK_QUEUE），单键 JSON，低并发足够。
// secret 走 Worker secret_text 绑定，代码里不写死。

const PROTOCOL_VERSION = "2025-03-26";
const SERVER_INFO = { name: "wechat-ilinkbot-hark", version: "0.1.0"};
const LEASE_SECS = 600;
const QUEUE_KEY = "queue-v1";

const TOOLS = [
{
name: "hark_claim_tasks",
description:
"领取待处理的微信任务（用户在微信里点名 Hark 的消息）。领后任务进入 processing 并带租约，超时未交回复会自动回到待办。",
inputSchema: {
type: "object",
properties: {
limit: { type: "integer", minimum: 1, maximum: 20, description: "最多领几条，默认 5"},
},
},
},
{
name: "hark_submit_reply",
description: "提交某个任务的回复。回复会被带前缀发回微信。",
inputSchema: {
type: "object",
properties: {
task_id: { type: "string", description: "hark_claim_tasks 返回的任务 id"},
reply: { type: "string", description: "回复正文（不用带前缀）"},
},
required: ["task_id", "reply"],
},
},
{
name: "hark_heartbeat",
description: "报活，返回当前待办任务数。",
inputSchema: { type: "object", properties: {}},
},
];

function json(code, payload) {
return new Response(JSON.stringify(payload), {
status: code,
headers: { "Content-Type": "application/json"},
});
}

function timingSafeEqual(a, b) {
if (!a ||!b || a.length!== b.length) return false;
let diff = 0;
for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
return diff === 0;
}

async function loadQueue(env) {
const raw = await env.HARK_QUEUE.get(QUEUE_KEY);
if (!raw) return { tasks: [], hark_last_heartbeat: null};
try {
const q = JSON.parse(raw);
if (!Array.isArray(q.tasks)) q.tasks = [];
return q;
} catch {
return { tasks: [], hark_last_heartbeat: null};
}
}

async function saveQueue(env, q) {
// 只保留最近 500 条，避免 KV 值无限增长
if (q.tasks.length > 500) q.tasks = q.tasks.slice(-500);
await env.HARK_QUEUE.put(QUEUE_KEY, JSON.stringify(q));
}

function reclaimExpired(q, now) {
for (const t of q.tasks) {
if (t.status === "processing" && t.lease_until && t.lease_until < now) {
t.status = "pending";
t.claimed_at = null;
t.lease_until = null;
}
}
}

function counts(q) {
const c = { pending: 0, processing: 0, done: 0, delivered: 0};
for (const t of q.tasks) if (c[t.status]!== undefined) c[t.status]++;
return c;
}

function toolResult(payload, isError = false) {
return {
content: [{ type: "text", text: JSON.stringify(payload)}],
structuredContent: payload,
isError,
};
}

async function handleJsonRpc(env, msg) {
const method = msg.method || "";
const id = msg.id;
const params = msg.params || {};
const result = (value) => ({ jsonrpc: "2.0", id, result: value});
const error = (code, message) => ({ jsonrpc: "2.0", id, error: { code, message}});

if (method === "initialize") {
return result({
protocolVersion: params.protocolVersion || PROTOCOL_VERSION,
capabilities: { tools: { listChanged: false}},
serverInfo: SERVER_INFO,
});
}
if (method.startsWith("notifications/")) return null;
if (method === "ping") return result({});
if (method === "tools/list") return result({ tools: TOOLS});
if (method === "tools/call") {
const name = params.name || "";
const args = params.arguments || {};
const now = Date.now() / 1000;
const q = await loadQueue(env);
reclaimExpired(q, now);

if (name === "hark_claim_tasks") {
const limit = Math.max(1, Math.min(parseInt(args.limit || 5, 10) || 5, 20));
const picked = q.tasks.filter((t) => t.status === "pending").slice(0, limit);
for (const t of picked) {
t.status = "processing";
t.claimed_at = now;
t.lease_until = now + LEASE_SECS;
}
await saveQueue(env, q);
const tasks = picked.map((t) => {
const task = {
task_id: t.id,
text: t.text,
created_at: t.created_at,
lease_until: t.lease_until,
};
if (t.quoted_text) task.quoted_text = t.quoted_text;
if (t.quoted_kind) task.quoted_kind = t.quoted_kind;
if (t.context) task.context = t.context;
return task;
});
return result(toolResult({ tasks, count: tasks.length}));
}
if (name === "hark_submit_reply") {
const taskId = String(args.task_id || "");
const reply = String(args.reply || "");
if (!taskId ||!reply) {
return result(toolResult({ ok: false, error: "task_id 和 reply 必填"}, true));
}
const t = q.tasks.find((x) => x.id === taskId);
const ok =!!t && (t.status === "processing" || t.status === "pending");
if (ok) {
t.status = "done";
t.reply = reply;
t.completed_at = now;
await saveQueue(env, q);
}
const payload = { ok, task_id: taskId};
if (!ok) payload.error = "任务不存在或已完成";
return result(toolResult(payload,!ok));
}
if (name === "hark_heartbeat") {
q.hark_last_heartbeat = now;
await saveQueue(env, q);
const c = counts(q);
return result(toolResult({ ok: true, pending: c.pending, processing: c.processing}));
}
return result(toolResult({ ok: false, error: "未知工具 " + name}, true));
}
if (id === undefined || id === null) return null;
return error(-32601, "method not found: " + method);
}

export default {
async fetch(request, env) {
const url = new URL(request.url);
const path = url.pathname;

if (path.startsWith("/mcp/")) {
const given = path.slice("/mcp/".length).replace(/^\/+|\/+$/g, "");
if (!timingSafeEqual(given, env.HARK_MCP_SECRET || "")) {
return json(404, { error: "not found"});
}
if (request.method === "GET") return json(405, { error: "method not allowed"});
if (request.method!== "POST") return json(405, { error: "method not allowed"});
let payload;
try {
payload = await request.json();
} catch {
return json(400, { jsonrpc: "2.0", id: null, error: { code: -32700, message: "parse error"}});
}
if (Array.isArray(payload)) {
const responses = [];
for (const m of payload) {
if (m && typeof m === "object") {
const r = await handleJsonRpc(env, m);
if (r!== null) responses.push(r);
}
}
if (!responses.length) return new Response(null, { status: 202});
return json(200, responses);
}
if (!payload || typeof payload!== "object") {
return json(400, { jsonrpc: "2.0", id: null, error: { code: -32600, message: "invalid request"}});
}
const response = await handleJsonRpc(env, payload);
if (response === null) return new Response(null, { status: 202});
return json(200, response);
}

if (path.startsWith("/internal/")) {
const given = request.headers.get("X-Internal-Secret") || "";
if (!timingSafeEqual(given, env.HARK_INTERNAL_SECRET || "")) {
return json(401, { error: "unauthorized"});
}
const now = Date.now() / 1000;
const q = await loadQueue(env);
reclaimExpired(q, now);

if (path === "/internal/enqueue" && request.method === "POST") {
let body;
try {
body = await request.json();
} catch {
return json(400, { error: "invalid json"});
}
const text = String((body && body.text) || "").trim();
if (!text) return json(400, { error: "text 必填"});
const clientKey = (body && body.client_key) || null;
if (clientKey) {
const existing = q.tasks.find((t) => t.client_key === clientKey);
if (existing) return json(200, { task_id: existing.id, created: false});
}
const task = {
id: crypto.randomUUID().replace(/-/g, ""),
client_key: clientKey,
text,
quoted_text: (body && body.quoted_text) || null,
quoted_kind: (body && body.quoted_kind) || null,
context:
body && body.context && typeof body.context === "object"? body.context: null,
status: "pending",
reply: null,
created_at: now,
claimed_at: null,
lease_until: null,
completed_at: null,
delivered_at: null,
};
q.tasks.push(task);
await saveQueue(env, q);
return json(201, { task_id: task.id, created: true});
}
if (path === "/internal/replies" && request.method === "GET") {
const done = q.tasks
.filter((t) => t.status === "done")
.sort((a, b) => (a.completed_at || 0) - (b.completed_at || 0));
for (const t of done) {
t.status = "delivered";
t.delivered_at = now;
}
await saveQueue(env, q);
return json(200, {
replies: done.map((t) => ({
task_id: t.id,
client_key: t.client_key,
text: t.text,
reply: t.reply,
completed_at: t.completed_at,
})),
});
}
if (path === "/internal/status" && request.method === "GET") {
const c = counts(q);
return json(200, {...c, hark_last_heartbeat: q.hark_last_heartbeat || null});
}
return json(404, { error: "not found"});
}

return json(404, { error: "not found"});
},
};

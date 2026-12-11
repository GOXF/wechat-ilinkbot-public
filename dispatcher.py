"""wechat-ilinkbot 三层回复分发层（第一版骨架）。

落点：在现有定制 daemon 的 handler 前插入 Dispatcher，不改 ilink.py、
不新增第二个 poller。daemon 原有的发帖入库、notify/ntfy 兜底不在本模块
范围内，由 daemon 侧保留。

路由顺序（用户已定）：
    昵称显式点名 -> 引用查出站登记表 -> 引用前缀兜底
    -> 未过期粘性 -> 默认 Muse

本模块只做纯逻辑 + SQLite 登记，不含任何真实凭据/session，
不直接调用微信发送；发送经 Sender 接口串行排队。
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol, Sequence

BACKENDS = ("muse", "hark", "grok")
PREFIXES = {"muse": "【Muse】", "hark": "【Hark】", "grok": "【Grok】", "system": "【系统】"}
_SEPARATORS = " \t，,：:、-—"


# ---------------------------------------------------------------- 配置

@dataclass
class DispatchConfig:
    dispatch_enabled: bool = True          # 回滚开关：关则全部走默认后端
    default_backend: str = "muse"
    sticky_ttl_sec: float = 600            # 粘性 10 分钟
    quote_routing_enabled: bool = True
    sticky_enabled: bool = True
    fanout_enabled: bool = True
    prefix_each_bubble: bool = True
    outbound_retention_days: int = 30
    outbound_retention_max: int = 10000
    hark_enabled: bool = False             # 补账号并验收后才开启
    grok_enabled: bool = False             # Grok Bot webhook/routine 接通并验收后才开启
    aliases: dict = field(default_factory=lambda: {
        "muse": ["Muse"],
        "hark": ["Hark"],
        "grok": ["Grok"],
    })
    fanout_aliases: tuple = ("你们都", "你们三个", "你们两个", "Muse和Hark", "Hark和Claude")


# ---------------------------------------------------------------- 数据结构

@dataclass
class InboundMessage:
    text: str
    message_id: Optional[str] = None
    quoted_message_id: Optional[str] = None
    quoted_text: Optional[str] = None


@dataclass
class Route:
    backends: tuple          # ("muse",) / ("hark",) / ("muse", "hark") / ("system",)
    layer: str               # nickname / nickname_fanout / quote / sticky / default / disabled / unknown_alias
    text: str                # 剥离称呼后的正文
    matched_alias: Optional[str] = None


@dataclass
class Segment:
    """连发拆段后的一段任务。"""
    owner_id: str
    backends: tuple
    layer: str
    texts: list
    message_ids: list
    quoted_texts: list = field(default_factory=list)
    trace_id: str = field(default_factory=lambda: uuid.uuid4().hex[:16])

    @property
    def text(self) -> str:
        return "\n".join(self.texts)


@dataclass
class InboundContext:
    owner_id: str
    text: str
    messages: list
    route_layer: str
    trace_id: str
    quoted_texts: list = field(default_factory=list)


@dataclass
class SendJob:
    owner_id: str
    backend: str             # muse / hark / system
    text: str                # 已带前缀
    idempotency_key: str
    origin: str = "interactive"   # interactive / proactive / system_alert
    priority: int = 1             # 0 系统告警 > 1 交互回复 > 2 普通主动推送


@dataclass
class SendResult:
    client_id: str
    message_id: Optional[str] = None
    status: str = "sent"     # sent / failed / uncertain


@dataclass
class ProcessResult:
    duplicate: bool = False
    segments: list = field(default_factory=list)
    jobs: list = field(default_factory=list)


# ---------------------------------------------------------------- SQLite 登记

class DispatchStore:
    """出站登记 / 粘性状态 / 批次认领。默认内存库，生产传文件路径。"""

    def __init__(self, db_path: str = ":memory:"):
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock, self._conn:
            if db_path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS outbound_messages (
                    client_id   TEXT PRIMARY KEY,
                    message_id  TEXT,
                    owner_id    TEXT NOT NULL,
                    backend     TEXT NOT NULL,
                    origin      TEXT NOT NULL,
                    prefix      TEXT,
                    text_hash   TEXT,
                    send_status TEXT NOT NULL,
                    created_at  REAL NOT NULL,
                    expires_at  REAL
                );
                CREATE INDEX IF NOT EXISTS idx_outbound_message_id
                    ON outbound_messages(message_id);
                CREATE TABLE IF NOT EXISTS sticky_state (
                    owner_id     TEXT PRIMARY KEY,
                    last_backend TEXT NOT NULL,
                    updated_at   REAL NOT NULL,
                    expires_at   REAL NOT NULL,
                    source       TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS processed_batches (
                    batch_key        TEXT PRIMARY KEY,
                    owner_id         TEXT NOT NULL,
                    message_ids_hash TEXT,
                    status           TEXT NOT NULL,
                    claimed_at       REAL NOT NULL,
                    completed_at     REAL
                );
                """
            )

    # 出站登记 ------------------------------------------------------
    def register_outbound(self, *, client_id, message_id, owner_id, backend,
                          origin, text, status="sent", now=None,
                          retention_days=30):
        now = time.time() if now is None else now
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO outbound_messages VALUES (?,?,?,?,?,?,?,?,?,?)",
                (client_id, message_id, owner_id, backend, origin,
                 PREFIXES.get(backend),
                 hashlib.sha256(text.encode()).hexdigest(),
                 status, now, now + retention_days * 86400),
            )

    def lookup_outbound_backend(self, message_id):
        """按被引 message_id 查发送后端；查不到返回 None，不猜。"""
        if not message_id:
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT backend FROM outbound_messages WHERE message_id=?",
                (message_id,),
            ).fetchone()
        return row["backend"] if row else None

    def prune_outbound(self, *, now=None, retention_max=10000):
        now = time.time() if now is None else now
        with self._lock, self._conn:
            self._conn.execute(
                "DELETE FROM outbound_messages WHERE expires_at IS NOT NULL AND expires_at<?",
                (now,))
            self._conn.execute(
                """DELETE FROM outbound_messages WHERE client_id IN (
                       SELECT client_id FROM outbound_messages
                       ORDER BY created_at DESC LIMIT -1 OFFSET ?)""",
                (retention_max,))

    # 粘性 ----------------------------------------------------------
    def set_sticky(self, owner_id, backend, *, source, ttl_sec, now=None):
        now = time.time() if now is None else now
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO sticky_state VALUES (?,?,?,?,?)",
                (owner_id, backend, now, now + ttl_sec, source))

    def get_sticky(self, owner_id, *, now=None):
        """返回未过期的粘性后端，过期/无记录返回 None。"""
        now = time.time() if now is None else now
        with self._lock:
            row = self._conn.execute(
                "SELECT last_backend, expires_at FROM sticky_state WHERE owner_id=?",
                (owner_id,)).fetchone()
        if row and row["expires_at"] > now:
            return row["last_backend"]
        return None

    # 批次认领 --------------------------------------------------------
    def claim_batch(self, batch_key, owner_id, message_ids, *, now=None):
        """先认领再处理；已认领过返回 False（防重投重复回复）。"""
        now = time.time() if now is None else now
        ids_hash = hashlib.sha256(
            "|".join(m or "" for m in message_ids).encode()).hexdigest()
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO processed_batches VALUES (?,?,?,?,?,NULL)",
                (batch_key, owner_id, ids_hash, "claimed", now))
            return cur.rowcount == 1

    def complete_batch(self, batch_key, *, now=None):
        now = time.time() if now is None else now
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE processed_batches SET status='completed', completed_at=? "
                "WHERE batch_key=?", (now, batch_key))


# ---------------------------------------------------------------- Adapter 接口

class BackendAdapter(Protocol):
    name: str

    def handle(self, ctx: InboundContext) -> "str | Sequence[str]":
        """返回一条回复文本，或多气泡文本序列（不带前缀，前缀由分发层加）。"""
        ...


class HarkStubAdapter:
    """Hark 未补账号前的 stub：明确回复待补账号，绝不由 Muse 冒充。"""
    name = "hark"

    def handle(self, ctx: InboundContext) -> str:
        return "待补账号，尚未接通。"


class GrokStubAdapter:
    """Grok Bot 未接通前的 stub：明确回复待接通，绝不由其他后端冒充。

    TODO(接入点)：参考 wechat-ilink-grokbot-bridge，分发后把 Grok 段
    批次落盘 pending 队列，再用签名 webhook 唤醒 Grok Bot routine
    认领处理；webhook 密钥只进 secrets 文件/密码库，不进仓库。
    """
    name = "grok"

    def handle(self, ctx: InboundContext) -> str:
        return "待接通，尚未配置 Grok Bot。"


class ClaudeAdapter:
    """Muse adapter 占位。

    TODO(接入点)：在这里接 Muse 的真实唤醒/处理通道（hook 队列或
    中立 dispatcher 投递），输入 InboundContext，返回回复文本。
    本骨架不编造 Muse API；未接通前调用直接抛错，由分发层带
    【Muse】前缀报错，不切换到 Hark 冒充。
    """
    name = "muse"

    def handle(self, ctx: InboundContext) -> str:
        raise NotImplementedError("TODO: Muse adapter 尚未接通")


# ---------------------------------------------------------------- Sender 接口

class Sender(Protocol):
    def enqueue(self, job: SendJob) -> SendResult:
        """把一条发送任务入串行队列并返回结果。"""
        ...


class SerialSender:
    """串行发送队列的最小实现：同一时刻只发一条，避免多气泡交错。

    send_fn(job) -> message_id|None 是唯一对接点，生产环境在 daemon 侧
    接到现有 ilink send/proactive（具体函数名待实机核对，不在此猜）。
    """

    def __init__(self, send_fn: Callable[[SendJob], Optional[str]]):
        self._send_fn = send_fn
        self._lock = threading.Lock()

    def enqueue(self, job: SendJob) -> SendResult:
        with self._lock:
            try:
                message_id = self._send_fn(job)
            except Exception:
                return SendResult(client_id=job.idempotency_key, status="failed")
        return SendResult(client_id=job.idempotency_key,
                          message_id=message_id, status="sent")


class InMemorySender:
    """测试/本地用：只记录任务，不真发。"""

    def __init__(self):
        self.jobs: list = []
        self._seq = 0

    def enqueue(self, job: SendJob) -> SendResult:
        self.jobs.append(job)
        self._seq += 1
        return SendResult(client_id=job.idempotency_key,
                          message_id=f"mem-{self._seq}", status="sent")


def make_idempotency_key(batch_key: str, backend: str,
                         segment_index: int, bubble_index: int = 0) -> str:
    raw = f"{batch_key}|{backend}|{segment_index}|{bubble_index}"
    return "ilinkbot-" + hashlib.sha256(raw.encode()).hexdigest()[:32]


def with_prefix(backend: str, text: str) -> str:
    prefix = PREFIXES[backend]
    return text if text.startswith(prefix) else prefix + text


# ---------------------------------------------------------------- 分发器

class Dispatcher:
    def __init__(self, store: Optional[DispatchStore] = None,
                 config: Optional[DispatchConfig] = None,
                 adapters: Optional[dict] = None,
                 sender: Optional[Sender] = None,
                 clock: Callable[[], float] = time.time):
        self.store = store or DispatchStore()
        self.config = config or DispatchConfig()
        self.adapters = adapters or {
            "muse": ClaudeAdapter(),
            "hark": HarkStubAdapter(),
            "grok": GrokStubAdapter(),
        }
        self.sender = sender or InMemorySender()
        self._clock = clock

    # 昵称匹配：只认消息开头，正文中间提及不触发 -------------------
    def _match_leading(self, text: str):
        """返回 (kind, backend_or_None, stripped_text, alias)。

        kind: fanout / backend / unknown_at / None
        """
        stripped = text.lstrip()
        candidates = []
        if self.config.fanout_enabled:
            candidates += [(a, "fanout", None) for a in self.config.fanout_aliases]
        for backend, names in self.config.aliases.items():
            candidates += [(a, "backend", backend) for a in names]
        # 长别名优先，避免短别名先吃掉长别名的前缀
        for alias, kind, backend in sorted(candidates, key=lambda c: -len(c[0])):
            if not stripped.lower().startswith(alias.lower()):
                continue
            rest = stripped[len(alias):]
            # 别名后紧跟 ASCII 字母/数字视为普通单词（如 ClaudeCode），不触发
            if rest and rest[0].isascii() and rest[0].isalnum():
                continue
            return kind, backend, rest.lstrip(_SEPARATORS), alias
        # 显式 @未知昵称：不猜后端，提示改用已配置昵称
        m = re.match(r"@([^\s，,：:、]{1,20})", stripped)
        if m:
            return "unknown_at", None, stripped, m.group(1)
        return None, None, stripped, None

    def route_message(self, owner_id: str, msg: InboundMessage) -> Route:
        cfg = self.config
        if not cfg.dispatch_enabled:
            return Route((cfg.default_backend,), "disabled", msg.text)

        kind, backend, text, alias = self._match_leading(msg.text)
        if kind == "fanout":
            return Route(BACKENDS, "nickname_fanout", text, alias)
        if kind == "backend":
            return Route((backend,), "nickname", text, alias)
        if kind == "unknown_at":
            return Route(("system",), "unknown_alias", text, alias)

        if cfg.quote_routing_enabled:
            quoted_backend = self.store.lookup_outbound_backend(
                msg.quoted_message_id)
            if quoted_backend in BACKENDS:
                return Route((quoted_backend,), "quote", text)
            # 登记表查不到时，仅按引用原文前缀兜底；系统/无标记不猜
            if msg.quoted_text:
                for b in BACKENDS:
                    if msg.quoted_text.startswith(PREFIXES[b]):
                        return Route((b,), "quote", text)

        if cfg.sticky_enabled:
            sticky = self.store.get_sticky(owner_id, now=self._clock())
            if sticky in BACKENDS:
                return Route((sticky,), "sticky", text)

        return Route((cfg.default_backend,), "default", text)

    # 连发逐条路由拆段 ----------------------------------------------
    def dispatch(self, owner_id: str,
                 messages: Sequence[InboundMessage]) -> list:
        """逐条路由后合并成段；昵称/引用成功路由时更新粘性。"""
        cfg = self.config
        if not cfg.dispatch_enabled:
            if not messages:
                return []
            return [Segment(owner_id, (cfg.default_backend,), "disabled",
                            [m.text for m in messages],
                            [m.message_id for m in messages])]

        segments: list = []
        for msg in messages:
            route = self.route_message(owner_id, msg)
            # 同批内：显式点名/引用之后无昵称的连发归入上一段，
            # 直到下一个显式昵称出现
            continuation = (
                segments
                and route.layer in ("sticky", "default")
                and segments[-1].layer in ("nickname", "quote")
                and len(segments[-1].backends) == 1
            )
            if continuation:
                seg = segments[-1]
                seg.texts.append(route.text)
                seg.message_ids.append(msg.message_id)
            elif (segments and route.layer == "nickname"
                  and segments[-1].layer == "nickname"
                  and segments[-1].backends == route.backends):
                seg = segments[-1]
                seg.texts.append(route.text)
                seg.message_ids.append(msg.message_id)
            else:
                seg = Segment(owner_id, route.backends, route.layer,
                              [route.text], [msg.message_id])
                segments.append(seg)
            if msg.quoted_text:
                seg.quoted_texts.append(msg.quoted_text)

            # 只在昵称/引用成功路由到单一后端时更新粘性；
            # fanout、系统、主动推送都不更新
            if route.layer in ("nickname", "quote") and len(route.backends) == 1:
                self.store.set_sticky(
                    owner_id, route.backends[0], source=route.layer,
                    ttl_sec=cfg.sticky_ttl_sec, now=self._clock())
        return segments

    # 处理一批入站：认领 -> 逐段调 adapter -> 串行发送 -------------
    def process(self, owner_id: str, messages: Sequence[InboundMessage],
                batch_key: Optional[str] = None) -> ProcessResult:
        if batch_key is None:
            ids = [m.message_id for m in messages]
            batch_key = (hashlib.sha256(
                (owner_id + "|" + "|".join(i or "" for i in ids)).encode()
            ).hexdigest() if all(ids) else uuid.uuid4().hex)

        if not self.store.claim_batch(
                batch_key, owner_id, [m.message_id for m in messages],
                now=self._clock()):
            return ProcessResult(duplicate=True)

        segments = self.dispatch(owner_id, messages)
        jobs: list = []
        for seg_index, seg in enumerate(segments):
            for backend in seg.backends:
                replies = self._call_backend(backend, seg)
                for bubble_index, reply in enumerate(replies):
                    text = (with_prefix(backend, reply)
                            if self.config.prefix_each_bubble or bubble_index == 0
                            else reply)
                    job = SendJob(
                        owner_id=owner_id, backend=backend, text=text,
                        idempotency_key=make_idempotency_key(
                            batch_key, backend, seg_index, bubble_index))
                    result = self.sender.enqueue(job)
                    self.store.register_outbound(
                        client_id=result.client_id,
                        message_id=result.message_id, owner_id=owner_id,
                        backend=backend, origin=job.origin, text=text,
                        status=result.status, now=self._clock(),
                        retention_days=self.config.outbound_retention_days)
                    jobs.append(job)
        self.store.complete_batch(batch_key, now=self._clock())
        return ProcessResult(duplicate=False, segments=segments, jobs=jobs)

    def _call_backend(self, backend: str, seg: Segment) -> list:
        if backend == "system":   # 未知 @昵称的澄清回复
            return ["没认出这个昵称，请用 Muse / Hark / Grok 点名，或直接发消息。"]
        adapter = self.adapters.get(backend)
        if adapter is None:
            return ["该后端尚未接通。"]
        ctx = InboundContext(owner_id=seg.owner_id, text=seg.text,
                             messages=seg.texts, route_layer=seg.layer,
                             trace_id=seg.trace_id,
                             quoted_texts=seg.quoted_texts)
        try:
            reply = adapter.handle(ctx)
        except NotImplementedError:
            return ["尚未接通，待搭建完成。"]
        except Exception:
            # 失败带自身前缀报错，不切换到另一后端冒充
            return ["处理失败，请稍后再试。"]
        if isinstance(reply, str):
            return [reply]
        return list(reply)

    # 主动推送：登记出站供引用路由，不更新粘性 ----------------------
    def send_proactive(self, owner_id: str, backend: str, text: str,
                       *, idempotency_key: Optional[str] = None) -> SendResult:
        assert backend in PREFIXES, backend
        job = SendJob(
            owner_id=owner_id, backend=backend,
            text=with_prefix(backend, text),
            idempotency_key=idempotency_key or ("ilinkbot-" + uuid.uuid4().hex),
            origin="proactive" if backend != "system" else "system_alert",
            priority=0 if backend == "system" else 2)
        result = self.sender.enqueue(job)
        self.store.register_outbound(
            client_id=result.client_id, message_id=result.message_id,
            owner_id=owner_id, backend=backend, origin=job.origin,
            text=job.text, status=result.status, now=self._clock(),
            retention_days=self.config.outbound_retention_days)
        return result

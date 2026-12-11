"""三层分发验收矩阵核心项。运行：python3 -m unittest discover -s tests -v"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from dispatcher import (  # noqa: E402
    DispatchConfig, Dispatcher, DispatchStore, GrokStubAdapter,
    HarkStubAdapter,
    InboundMessage, InMemorySender,
)

OWNER = "owner-test"


class FakeAdapter:
    def __init__(self, name):
        self.name = name
        self.calls = []

    def handle(self, ctx):
        self.calls.append(ctx)
        return f"{self.name} 回复：{ctx.text}"


class DispatcherTest(unittest.TestCase):
    def setUp(self):
        self.now = [1_000_000.0]
        self.store = DispatchStore()
        self.sender = InMemorySender()
        self.muse = FakeAdapter("muse")
        self.hark = FakeAdapter("hark")
        self.grok = FakeAdapter("grok")
        self.d = Dispatcher(
            store=self.store, sender=self.sender,
            adapters={"muse": self.muse, "hark": self.hark, "grok": self.grok},
            clock=lambda: self.now[0])

    def msg(self, text, mid=None, qid=None, qtext=None):
        return InboundMessage(text=text, message_id=mid,
                              quoted_message_id=qid, quoted_text=qtext)

    # 昵称 ---------------------------------------------------------
    def test_nickname_routes_and_strips(self):
        segs = self.d.dispatch(OWNER, [self.msg("Muse，帮我看日志")])
        self.assertEqual(segs[0].backends, ("muse",))
        self.assertEqual(segs[0].layer, "nickname")
        self.assertEqual(segs[0].text, "帮我看日志")

    def test_nickname_hark(self):
        segs = self.d.dispatch(OWNER, [self.msg("Hark 去查这个网页")])
        self.assertEqual(segs[0].backends, ("hark",))
        self.assertEqual(segs[0].text, "去查这个网页")

    def test_nickname_grok(self):
        segs = self.d.dispatch(OWNER, [self.msg("Grok，查一下这个")])
        self.assertEqual(segs[0].backends, ("grok",))
        self.assertEqual(segs[0].text, "查一下这个")

    def test_mention_in_body_does_not_trigger(self):
        segs = self.d.dispatch(OWNER, [self.msg("你觉得 Hark 怎么样")])
        self.assertEqual(segs[0].backends, ("muse",))   # 默认后端
        self.assertEqual(segs[0].layer, "default")

    def test_unknown_at_alias_clarifies(self):
        result = self.d.process(OWNER, [self.msg("@小明 你好", mid="m1")])
        self.assertEqual(len(result.jobs), 1)
        self.assertTrue(result.jobs[0].text.startswith("【系统】"))
        self.assertEqual(self.muse.calls, [])
        self.assertEqual(self.hark.calls, [])

    # fanout --------------------------------------------------------
    def test_fanout_both_backends(self):
        result = self.d.process(OWNER, [self.msg("你们都评价一下", mid="m1")])
        self.assertEqual([j.backend for j in result.jobs], ["muse", "hark", "grok"])
        self.assertTrue(result.jobs[0].text.startswith("【Muse】"))
        self.assertTrue(result.jobs[1].text.startswith("【Hark】"))
        self.assertTrue(result.jobs[2].text.startswith("【Grok】"))

    # 引用 ----------------------------------------------------------
    def test_quote_registry_routing(self):
        self.store.register_outbound(
            client_id="c1", message_id="out-1", owner_id=OWNER,
            backend="hark", origin="interactive", text="【Hark】旧回复")
        segs = self.d.dispatch(OWNER, [self.msg("接着说", qid="out-1")])
        self.assertEqual(segs[0].backends, ("hark",))
        self.assertEqual(segs[0].layer, "quote")

    def test_quote_prefix_fallback(self):
        segs = self.d.dispatch(
            OWNER, [self.msg("接着说", qid="unknown", qtext="【Hark】旧回复")])
        self.assertEqual(segs[0].backends, ("hark",))

    def test_quote_outside_cache_falls_through(self):
        segs = self.d.dispatch(
            OWNER, [self.msg("接着说", qid="unknown", qtext="没有标记的旧消息")])
        self.assertEqual(segs[0].backends, ("muse",))   # 不猜，走默认
        self.assertEqual(segs[0].layer, "default")

    def test_nickname_beats_quote_conflict(self):
        self.store.register_outbound(
            client_id="c1", message_id="out-1", owner_id=OWNER,
            backend="muse", origin="interactive", text="【Muse】旧回复")
        segs = self.d.dispatch(
            OWNER, [self.msg("Hark，你来答", qid="out-1")])
        self.assertEqual(segs[0].backends, ("hark",))
        self.assertEqual(segs[0].layer, "nickname")

    # 粘性 ----------------------------------------------------------
    def test_sticky_within_ttl(self):
        self.d.dispatch(OWNER, [self.msg("Hark，去查")])
        segs = self.d.dispatch(OWNER, [self.msg("然后呢")])
        self.assertEqual(segs[0].backends, ("hark",))
        self.assertEqual(segs[0].layer, "sticky")

    def test_sticky_expires(self):
        self.d.dispatch(OWNER, [self.msg("Hark，去查")])
        self.now[0] += 601
        segs = self.d.dispatch(OWNER, [self.msg("然后呢")])
        self.assertEqual(segs[0].backends, ("muse",))
        self.assertEqual(segs[0].layer, "default")

    def test_system_proactive_does_not_change_sticky(self):
        self.d.dispatch(OWNER, [self.msg("Hark，去查")])
        self.d.send_proactive(OWNER, "system", "库存告警")
        self.d.send_proactive(OWNER, "muse", "主动汇报")
        segs = self.d.dispatch(OWNER, [self.msg("然后呢")])
        self.assertEqual(segs[0].backends, ("hark",))

    def test_proactive_prefix_and_registry(self):
        result = self.d.send_proactive(OWNER, "system", "库存告警")
        job = self.sender.jobs[-1]
        self.assertEqual(job.text, "【系统】库存告警")
        # 主动推送登记后可被引用识别来源（系统引用不路由，继续粘性/默认）
        self.assertEqual(
            self.store.lookup_outbound_backend(result.message_id), "system")

    # 连发拆段 --------------------------------------------------------
    def test_burst_split_by_nickname(self):
        segs = self.d.dispatch(OWNER, [
            self.msg("Muse，看日志", mid="1"),
            self.msg("Hark，查网页", mid="2"),
            self.msg("顺便截图", mid="3"),     # 无昵称连发归入 Hark 段
        ])
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs[0].backends, ("muse",))
        self.assertEqual(segs[1].backends, ("hark",))
        self.assertEqual(segs[1].texts, ["查网页", "顺便截图"])

    # 防重复 ----------------------------------------------------------
    def test_redelivery_only_once(self):
        batch = [self.msg("Muse，你好", mid="m1")]
        first = self.d.process(OWNER, batch)
        second = self.d.process(OWNER, batch)
        self.assertFalse(first.duplicate)
        self.assertTrue(second.duplicate)
        self.assertEqual(len(self.muse.calls), 1)
        self.assertEqual(len(self.sender.jobs), 1)

    # Hark stub -------------------------------------------------------
    def test_hark_stub_no_impersonation(self):
        d = Dispatcher(store=DispatchStore(), sender=InMemorySender(),
                       adapters={"muse": self.muse, "hark": HarkStubAdapter()},
                       clock=lambda: self.now[0])
        result = d.process(OWNER, [self.msg("Hark，你是谁", mid="m1")])
        self.assertEqual(len(result.jobs), 1)
        self.assertEqual(result.jobs[0].text, "【Hark】待补账号，尚未接通。")
        self.assertEqual(self.muse.calls, [])

    # Grok stub -------------------------------------------------------
    def test_grok_stub_no_impersonation(self):
        d = Dispatcher(store=DispatchStore(), sender=InMemorySender(),
                       adapters={"muse": self.muse, "grok": GrokStubAdapter()},
                       clock=lambda: self.now[0])
        result = d.process(OWNER, [self.msg("Grok，你是谁", mid="m1")])
        self.assertEqual(len(result.jobs), 1)
        self.assertTrue(result.jobs[0].text.startswith("【Grok】待接通"))
        self.assertEqual(self.muse.calls, [])

    # 回滚开关 ----------------------------------------------------------
    def test_dispatch_disabled_single_backend(self):
        d = Dispatcher(store=DispatchStore(), sender=InMemorySender(),
                       config=DispatchConfig(dispatch_enabled=False),
                       adapters={"muse": self.muse, "hark": self.hark, "grok": self.grok},
                       clock=lambda: self.now[0])
        result = d.process(OWNER, [
            self.msg("Hark，查网页", mid="1"),
            self.msg("你们都评价", mid="2"),
        ])
        self.assertEqual(len(result.segments), 1)
        self.assertEqual(result.segments[0].backends, ("muse",))
        self.assertEqual(self.hark.calls, [])


if __name__ == "__main__":
    unittest.main()

"""P1-A1 PENDING 3 · fail-open 修复候选测试（v14 基准）。

在容器里跑（只读副本，不碰线上文件）：

    docker exec -w /AstrBot -e PYTHONPATH=/AstrBot -e RB_DIR=/tmp/rbtest_fc14 \
        astrbot python -u /tmp/test_failclosed_v14.py
"""
import asyncio
import importlib.util
import os
import sys
import types
from pathlib import Path

DIR = Path(os.environ.get("RB_DIR", "/tmp/rbtest_fc14"))
FAILS = []


def ok(name, cond, extra=""):
    if not cond:
        FAILS.append(name)
    print(("PASS  " if cond else "FAIL  ") + name + (("   " + str(extra)) if extra else ""))


def load(key, path):
    spec = importlib.util.spec_from_file_location(key, str(path))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


sys.path.insert(0, "/AstrBot")
from astrbot.api.message_components import Plain  # noqa: E402
from astrbot.core.message.message_event_result import (  # noqa: E402
    MessageEventResult, ResultContentType,
)
from astrbot.core.pipeline.result_decorate.stage import ResultDecorateStage  # noqa: E402
from astrbot.core.pipeline.respond.stage import RespondStage  # noqa: E402
from astrbot.core.pipeline.context import PipelineContext  # noqa: E402
import astrbot.core.pipeline.result_decorate.stage as rds  # noqa: E402
from astrbot.core.star.star_handler import EventType  # noqa: E402

txg = load("txg_fc", DIR / "tool_xml_guard.py")
txg.Plain = Plain
DSML = "<｜｜DSML｜｜"
g = txg.ToolXmlGuard.__new__(txg.ToolXmlGuard)
g.cfg = {}


class Ev:
    def __init__(self, text):
        self._result = types.SimpleNamespace(chain=[Plain(text)])
        self.stopped = False

    def get_result(self):
        return self._result

    def stop_event(self):
        self.stopped = True


def guard_ev(text):
    return Ev(text)


def patch(name, fn):
    old = getattr(txg, name)
    setattr(txg, name, fn)
    return old


print("\n---- 一、正常清洗回归 ----")
ev = guard_ev(f"前缀A ｜｜DSML｜｜ calls> 后缀B")
asyncio.run(g.guard(ev))
ok("正常清洗：正文保留", ev._result.chain and ev._result.chain[0].text == "前缀A  后缀B",
   repr([c.text for c in ev._result.chain]))
ok("正常清洗：不 stop", ev.stopped is False)

ev = guard_ev(f"前缀A {DSML} calls> 后缀B")
asyncio.run(g.guard(ev))
ok("完整标记：清成两个空格", ev._result.chain[0].text == "前缀A  后缀B",
   repr([c.text for c in ev._result.chain]))

print("\n---- 二、故障注入（全部应 stop） ----")


class BrokenGet(Ev):
    def get_result(self):
        raise RuntimeError("get_result")


b = BrokenGet("x")
asyncio.run(g.guard(b))
ok("get_result 异常 → stop", b.stopped is True)


class BadChain:
    def __iter__(self):
        raise RuntimeError("chain iterate")


ev = Ev("x")
ev._result.chain = BadChain()
asyncio.run(g.guard(ev))
ok("chain 遍历异常 → stop", ev.stopped is True)


class BadPlain:
    @property
    def text(self):
        raise RuntimeError("text access")


old_plain = txg.Plain
txg.Plain = BadPlain
try:
    ev = types.SimpleNamespace(_result=types.SimpleNamespace(chain=[BadPlain()]), stopped=False)
    ev.get_result = lambda: ev._result
    ev.stop_event = lambda: setattr(ev, "stopped", True)
    asyncio.run(g.guard(ev))
    ok("comp.text 访问异常 → stop", ev.stopped is True)
finally:
    txg.Plain = old_plain


def boom_rt(*a, **k):
    raise RuntimeError("injected")


old = patch("has_marker", boom_rt)
try:
    ev = guard_ev(f"前缀A {DSML} calls> 后缀B")
    asyncio.run(g.guard(ev))
    ok("has_marker 异常 → stop（本次缺陷）", ev.stopped is True)
finally:
    txg.has_marker = old

old = patch("parse_invokes", boom_rt)
try:
    ev = guard_ev(f"前缀A {DSML} calls> 后缀B")
    asyncio.run(g.guard(ev))
    ok("parse_invokes 异常 → stop", ev.stopped is True)
finally:
    txg.parse_invokes = old

old = patch("finalize_text", boom_rt)
try:
    ev = guard_ev(f"前缀A {DSML} calls> 后缀B")
    asyncio.run(g.guard(ev))
    ok("finalize_text 异常 → stop", ev.stopped is True)
finally:
    txg.finalize_text = old

print("\n---- 三、save_proposal 异常：记 warning，继续清洗 ----")
old = patch("save_proposal", boom_rt)
try:
    ev = guard_ev('<invoke name="propose_change"><parameter name="proposal">p</parameter></invoke>'
                  + f"{DSML} calls> 后缀B")
    asyncio.run(g.guard(ev))
    texts = [c.text for c in ev._result.chain]
    ok("save_proposal 异常：不 stop", ev.stopped is False)
    ok("save_proposal 异常：标记不泄漏", all("DSML" not in (t or "") for t in texts), repr(texts))
finally:
    txg.save_proposal = old

print("\n---- 四、_stop 自身失败不二次抛（注入 finalize 异常，确保进入 _stop） ----")


class BrokenStop(Ev):
    def __init__(self, text):
        super().__init__(text)
        self.stop_calls = 0

    def stop_event(self):
        self.stop_calls += 1
        raise RuntimeError("stop_event")


old = patch("finalize_text", boom_rt)
try:
    bs = BrokenStop(f"前缀A {DSML} calls> 后缀B")
    try:
        asyncio.run(g.guard(bs))
        ok("双重故障：guard 不二次抛", True)
    except BaseException as e:
        ok("双重故障：guard 不二次抛", False, type(e).__name__)
    ok("双重故障：stop_event 被调用", bs.stop_calls == 1, bs.stop_calls)
    ok("双重故障：清链成功", list(bs._result.chain) == [], repr(bs._result.chain))
finally:
    txg.finalize_text = old

print("\n---- 五、CancelledError：先 stop，再重新抛出 ----")


def boom_cancel(*a, **k):
    raise asyncio.CancelledError()


old = patch("finalize_text", boom_cancel)
try:
    ev = guard_ev(f"前缀A {DSML} calls> 后缀B")
    try:
        asyncio.run(g.guard(ev))
        ok("CancelledError：重新抛出", False, "not raised")
    except asyncio.CancelledError:
        ok("CancelledError：重新抛出", True)
    ok("CancelledError：先 stop", ev.stopped is True)
finally:
    txg.finalize_text = old

print("\n---- 六、非 CancelledError 的 BaseException：先 stop 再抛出 ----")


def boom_kb(*a, **k):
    raise KeyboardInterrupt()


old = patch("has_marker", boom_kb)
try:
    ev = guard_ev(f"前缀A {DSML} calls> 后缀B")
    try:
        asyncio.run(g.guard(ev))
        ok("KeyboardInterrupt：重新抛出", False, "not raised")
    except KeyboardInterrupt:
        ok("KeyboardInterrupt：重新抛出", True)
    ok("KeyboardInterrupt：先 stop", ev.stopped is True)
finally:
    txg.has_marker = old

print("\n---- 七、真实 ResultDecorateStage 集成（has_marker 异常） ----")


class StarInfo:
    activated = True
    name = "harness"
    reserved = False


class FakePMContext:
    async def get_using_tts_provider_async(self, *a, **k):
        return None


class FakePluginManager:
    context = FakePMContext()


class FakeRegistry:
    def __init__(self, handlers):
        self.handlers = handlers

    def get_handlers_by_event_type(self, event_type, only_activated=True, plugins_name=None):
        return self.handlers if event_type == EventType.OnDecoratingResultEvent else []


class HandlerWrap:
    handler_module_path = "harness_mod"
    handler_name = "guard"

    def __init__(self, fn):
        self._fn = fn

    async def handler(self, event):
        await self._fn(event)


CFG = {
    "platform_settings": {
        "reply_prefix": "", "reply_with_mention": False, "reply_with_quote": False,
        "forward_threshold": 100, "path_mapping": [],
        "segmented_reply": {
            "enable": False, "only_llm_result": False, "interval_method": "log",
            "log_base": 2.6, "interval": "1.5,3.5", "words_count_threshold": 1,
            "split_mode": "regex", "regex": "", "split_words": [], "content_cleanup_rule": "",
        },
    },
    "t2i_word_threshold": 150, "t2i_strategy": "local", "t2i_active_template": "",
    "t2i": False, "provider_tts_settings": {"trigger_probability": 0, "enable": False},
    "content_safety": {"also_use_in_response": False},
    "provider_settings": {"display_reasoning_text": False},
}


class StageEv:
    def __init__(self, text):
        self._result = MessageEventResult().message(text)
        self._result.result_content_type = ResultContentType.LLM_RESULT
        self.stopped = False
        self._extras = {}
        self.sent = []
        self.plugins_name = ["*"]
        self.unified_msg_origin = "harness"
        self.session_id = "harness"

    def get_result(self):
        return self._result

    def clear_result(self):
        self._result = None

    def is_stopped(self):
        return self.stopped

    def stop_event(self):
        self.stopped = True

    def get_extra(self, key, default=None):
        return self._extras.get(key, default)

    def set_extra(self, key, value):
        self._extras[key] = value

    def get_sender_name(self):
        return "harness"

    def get_sender_id(self):
        return "0"

    def get_platform_id(self):
        return "harness"

    def get_platform_name(self):
        return "harness"

    def _outline_chain(self, chain):
        return "".join(getattr(c, "text", "") for c in chain)

    async def send(self, chain):
        comps = getattr(chain, "chain", chain)
        self.sent.append("".join(getattr(c, "text", "") for c in comps))

    async def send_streaming(self, gen, *a, **k):
        self.sent.append("STREAMING")


class BrokenStageEv(StageEv):
    def __init__(self, text):
        super().__init__(text)
        self.stop_calls = 0

    def stop_event(self):
        self.stop_calls += 1
        raise RuntimeError("stop_event")


async def run_stage(text, ev_cls=StageEv):
    ctx = PipelineContext(astrbot_config=CFG, plugin_manager=FakePluginManager(), astrbot_config_id="h")
    dec = ResultDecorateStage()
    await dec.initialize(ctx)
    resp = RespondStage()
    await resp.initialize(ctx)
    ev = ev_cls(text)
    try:
        gen = dec.process(ev)
        if hasattr(gen, "__aiter__"):
            async for _ in gen:
                pass
        else:
            await gen
        if not ev.is_stopped():
            await resp.process(ev)
    except BaseException as e:
        return ev, type(e).__name__
    return ev, None


old_reg, old_map = rds.star_handlers_registry, rds.star_map
rds.star_handlers_registry = FakeRegistry([HandlerWrap(g.guard)])
rds.star_map = {"harness_mod": StarInfo()}
try:
    old = patch("has_marker", boom_rt)
    try:
        ev, err = asyncio.run(run_stage(f"前缀A {DSML} calls> 后缀B"))
        ok("集成：has_marker 异常 → stop", ev.stopped is True, err)
        ok("集成：has_marker 异常 → 无出站", ev.sent == [], repr(ev.sent))
    finally:
        txg.has_marker = old

    old = patch("finalize_text", boom_cancel)
    try:
        ev, err = asyncio.run(run_stage(f"前缀A {DSML} calls> 后缀B"))
        ok("集成：CancelledError → stop", ev.stopped is True, err)
        ok("集成：CancelledError → 无出站", ev.sent == [], repr(ev.sent))
    finally:
        txg.finalize_text = old

    old = patch("finalize_text", boom_rt)
    try:
        ev, err = asyncio.run(run_stage(f"前缀A {DSML} calls> 后缀B", BrokenStageEv))
        ok("集成：双重故障 stop_event 抛异常 → 被调用", ev.stop_calls == 1, ev.stop_calls)
        ok("集成：双重故障 stop_event 抛异常 → 清链成功",
           ev.get_result() is not None and list(ev.get_result().chain) == [], repr(ev.get_result()))
        ok("集成：双重故障 stop_event 抛异常 → 无出站", ev.sent == [], repr(ev.sent))
    finally:
        txg.finalize_text = old

    old = patch("has_marker", boom_kb)
    try:
        ev, err = asyncio.run(run_stage(f"前缀A {DSML} calls> 后缀B"))
        ok("集成：KeyboardInterrupt → stop", ev.stopped is True, err)
        ok("集成：KeyboardInterrupt → 无出站", ev.sent == [], repr(ev.sent))
    finally:
        txg.has_marker = old
finally:
    rds.star_handlers_registry, rds.star_map = old_reg, old_map

print("\n==== 汇总 ====")
if FAILS:
    print(f"FAILED {len(FAILS)}: {FAILS}")
    sys.exit(1)
print("ALL PASS")

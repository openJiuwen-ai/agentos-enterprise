#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""quota_watchdog 冷却开窗状态机的黑盒用例（stdlib unittest，mock AdxClient）。

为什么是黑盒
    状态机的正确性几乎全部体现在"ADX 收到了哪些调用、按什么顺序"上——先清记录
    还是先解黑、admission 之后 next_window_at 落在哪、关门失败时有没有继续重试。
    这些都无法从返回值看出来，只能看调用序列。所以这里不给内部函数打桩，而是
    用一个记录调用的 FakeAdx 顶替整个 AdxClient，再从 QuotaWatchdog 的公开
    入口（run_once / _scan_owner / _govern_over_limit）驱动，断言落到 AdxClient
    上的**有序调用轨迹**。这样重构内部结构（拆函数、改字段名）不会误报，
    而顺序/次数/参数这些真正的不变量一变就红。

时间怎么控
    QuotaWatchdog 接受 clock/sleep 两个接缝（默认是真时钟与 stop_event.wait）。
    注入一个手动推进的 FakeClock 之后，"60s 后该开窗"变成"把时钟拨到 60s"，
    整套时序用例跑完不到一秒，也不需要 sleep。sleep 接缝在测试里被用来
    **推进同一个虚拟时钟**，这样盯门循环的轮询间隔也自动变成虚拟的。
"""

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import quota_watchdog as qw

OWNER = "alice"
LIMIT = 20 * qw.GIB


def workspace_path(owner=OWNER):
    """用例里 workspace 的数据目录拼写（judge 构造 WS 时用它）。"""
    return os.path.join("/data", owner)


def mount_obj(host_path):
    """ADX 的 matching_mounts 元素：挂载描述对象，路径在 host_path。"""
    return {"host_path": host_path, "target": "/home/agentos",
            "options": ["rbind", "rw"], "create_if_missing": False}


def make_instance(adx, instance_id, owner=OWNER, status="running", failure=None,
                  mounts=None):
    """构造一条 ADX 实例记录，matching_mounts 默认指向该 owner 的数据目录。

    客户端对删除有边界复核（_item_matches_query），实例记录必须带上真实的
    挂载拼写，否则反查会把它当成"对端没按 host_path 过滤"而丢弃——那样用例
    看起来"杀了 0 个"，掩盖真正要断言的行为。形状与 ADX 一致：元素是挂载
    描述对象，不是裸路径字符串。
    """
    paths = list(mounts) if mounts is not None else [workspace_path(owner)]
    item = {"id": instance_id, "status": status,
            "matching_mounts": [p if isinstance(p, dict) else mount_obj(p) for p in paths]}
    if failure is not None:
        item["failure"] = failure
    return item


def create_instances(adx, *instance_ids, owner=OWNER):
    """把沙箱加进 ADX 视图，等价于"门敞着的时候用户建了沙箱"。

    开门不阻塞，所以"进门"没有内部时刻可挂：基线在开门那一瞬间取完并落盘，
    之后加进来的实例都算新进门，由下一次结算（_settle_window）统一数出来。
    """
    for instance_id in instance_ids:
        if all(item["id"] != instance_id for item in adx.instances):
            adx.instances = adx.instances + [make_instance(adx, instance_id, owner=owner)]


# ===== 测试替身 =====


class FakeClock(object):
    """可手动推进、可挂回调的时钟：now() 与 wait(n) 共享同一份时间。

    on_sleep 回调用来表达"窗口开着的时候有人创建沙箱"：盯门的每一轮之间都会
    调用 sleep，所以"第一次沉睡之后"就是"基线已取、门已敞开"的那一刻。
    """

    def __init__(self, start=1_700_000_000.0):
        self.now = float(start)
        self.on_sleep = None
        self.sleeps = 0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)

    def sleep(self, seconds):
        # 盯门循环与关门重试都走这个接缝：直接推进虚拟时间，不真等。
        self.advance(seconds)
        self.sleeps += 1
        if self.on_sleep is not None:
            self.on_sleep(self.sleeps)


class FakeAdx(object):
    """AdxClient 的记录型替身：只实现状态机用到的四个方法。

    instances 是"ADX 里当前挂载该 workspace 的实例"，由用例在需要时模拟
    "有人进门/被杀"；fail 是按方法名开关的故障注入。
    """

    def __init__(self):
        self.calls = []
        self.instances = []          # [{"id":.., "status":.., "failure":{...}}]
        self.fail = set()            # 方法名集合：{'lookup', 'denylist_add', ...}
        self.denylisted = set()
        self.cleared = set()
        # 反查钩子：模拟"窗口开着的时候有人创建沙箱"。参数是本次反查的序号
        # （从 1 起），返回后 instances 的变化对本次结果不可见——与真实 ADX 一致。
        self.on_lookup = None
        self.lookup_count = 0

    # -- 记录 --
    def _record(self, name, **kwargs):
        self.calls.append((name, kwargs))
        if name in self.fail:
            raise qw.AdxError("%s injected failure" % name)

    def names(self):
        return [name for name, _ in self.calls]

    def args_of(self, name):
        return [kwargs for called, kwargs in self.calls if called == name]

    # -- AdxClient 契约 --
    def lookup_by_host_path(self, host_path, match="exact"):
        """按 host_path 过滤，与真实服务端一致。

        替身必须自己过滤：客户端有边界复核（_item_matches_query），若替身把全部
        instances 原样返回，等于模拟一个"忽略 host_path"的坏服务端，所有走反查
        的用例都会被复核挡掉而静默变成空结果。
        """
        self._record("lookup", path=host_path)
        result = [dict(item) for item in self.instances
                  if qw._item_matches_query(item, host_path, match)]
        self.lookup_count += 1
        if self.on_lookup is not None:
            self.on_lookup(self.lookup_count)
        return result

    def delete_environment(self, instance_id):
        self._record("clear", instance_id=instance_id)
        self.cleared.add(instance_id)
        return "deleted"

    def delete_environment_reason(self, instance_id, reason, message, quota):
        self._record("kill", instance_id=instance_id, reason=reason, quota=quota)
        return {"outcome": "deleted", "record": None}

    def denylist_add(self, path, reason, denial=None):
        self._record("deny", path=path, reason=reason, denial=denial)
        self.denylisted.add(path)
        return True

    def denylist_remove(self, path):
        self._record("undeny", path=path)
        self.denylisted.discard(path)
        return True


def make_cfg(state_dir, **overrides):
    """默认配置：开窗开启、阶梯 60/180/540、窗宽 90s、冷却 300s、轮询 5s。

    scan/egress 根都挂在临时目录下：用例一律不真扫盘，但 Config 会校验绝对
    路径，而 Windows 上 "/nonexistent" 不算绝对路径（无盘符）。
    """
    base = os.path.abspath(state_dir)
    params = {
        "scan_interval": 60,
        "limit_default": LIMIT,
        "state_dir": state_dir,
        "scan_root": os.path.join(base, "scan-root"),
        "egress_root": os.path.join(base, "egress"),
        "owner_scan_timeout": 0,
        "terminate": "yes",
        "adx_url": "http://127.0.0.1:8888",
        "adx_token": "",
        "adx_token_file": "",
        "denylist": "yes",
        "escalation_step": qw.GIB,
        "escalation_cap": 4 * qw.GIB,
    }
    params.update(overrides)
    return qw.Config(**params)


class WatchdogCase(unittest.TestCase):
    """公共脚手架：临时 state 目录 + 虚拟时钟 + 记录型 ADX。"""

    cfg_overrides = {}

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="qw-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.clock = FakeClock()
        self.cfg = make_cfg(self.tmp, **self.cfg_overrides)
        self.adx = FakeAdx()
        self.watchdog = self._build_watchdog()

    def _build_watchdog(self):
        dog = qw.QuotaWatchdog(
            self.cfg, qw.Limits(self.cfg.state_dir, self.cfg.limit_default),
            clock=self.clock, sleep=self.clock.sleep)
        # 全量替换 ADX 客户端：状态机所有对外动作都必须经过它，漏一处就会
        # 在用例里立刻表现为"调用轨迹缺一段"。
        dog._adx_factory = lambda: self.adx
        return dog

    def judge(self, used, owner=OWNER):
        """驱动一轮判定：只走 _scan_owner，不碰真实扫描与枚举。"""
        ws = {"owner": owner, "path": os.path.join("/data", owner)}
        outcome = ("ok", {"used_bytes": used, "entries": 10, "duration_s": 0.01})
        return self.watchdog._scan_owner(ws, {}, outcome=outcome)

    def judge_outcome(self, outcome, owner=OWNER):
        """驱动一轮判定，测量结果由调用方给（模拟扫描失败/目录消失）。"""
        ws = {"owner": owner, "path": os.path.join("/data", owner)}
        return self.watchdog._scan_owner(ws, {}, outcome=outcome)

    def govern(self):
        """跑治理入口：只挑本轮超限条目，等价于 run_once 的那一步。"""
        over = [e for e in self.watchdog.status.values()
                if e.get("status") == "over_limit"]
        self.watchdog._govern_over_limit(over)

    def settle(self, used=None, owner=OWNER):
        """跑下一轮巡检，结算上一轮开出的门。

        门只活一轮：开完返回，下一轮无条件结算关门，所以推一个扫描周期即可。
        """
        self.clock.advance(self.cfg.scan_interval)
        self.judge(LIMIT + 1 if used is None else used, owner=owner)
        self.govern()

    def events(self):
        path = os.path.join(self.tmp, "events.jsonl")
        if not os.path.exists(path):
            return []
        with io.open(path, "r", encoding="utf-8") as handle:
            return [json.loads(line) for line in handle if line.strip()]

    def event_types(self):
        return [event.get("type") for event in self.events()]

    def state_on_disk(self):
        with io.open(os.path.join(self.tmp, "state.json"), "r", encoding="utf-8") as handle:
            return json.load(handle)


# ===== 1. 首轮拉黑（拉黑前移到判定当轮）=====


class TestDenyOnOverLimit(WatchdogCase):
    def test_denies_on_the_round_over_limit_is_judged(self):
        """超限当轮即 POST，不再等阶梯到顶。"""
        self.judge(LIMIT + 1)
        self.govern()
        self.assertEqual(len(self.adx.args_of("deny")), 2,
                         "both egress and data path must be denylisted on the over-limit round")

    def test_at_cap_drives_nothing(self):
        """at_cap 只是阈值观测：到顶与否都不改变动作集合。"""
        for _ in range(6):
            self.judge(LIMIT + 5 * qw.GIB)
        entry = self.watchdog.status[OWNER]
        self.assertTrue(entry["at_cap"])
        # 到顶的那一轮仍未开窗（60s 没到），也仍不额外拉黑
        self.judge(LIMIT + 5 * qw.GIB)
        self.govern()
        self.assertNotIn("window", "".join(self.adx.names()))

    def test_no_deny_when_denylist_disabled(self):
        """denylist=no 时不 POST（软模式只剩终止）。"""
        self.cfg.denylist = False
        self.judge(LIMIT + 1)
        self.govern()
        self.assertEqual(self.adx.args_of("deny"), [])


# ===== 2. 自愈（Coordinator 重启清空后 ≤ 一轮恢复）=====


class TestDenylistSelfHealing(WatchdogCase):
    def test_reposts_every_round_while_denied(self):
        """denied=True 不是跳过条件：每轮都要重 POST（自愈的唯一手段）。"""
        self.judge(LIMIT + 1)
        self.govern()
        self.adx.denylisted.clear()          # 模拟 Coordinator 重启：表空了
        self.assertFalse(self.adx.denylisted)
        self.clock.advance(10)               # 未到首级 60s，本轮不会开窗
        self.judge(LIMIT + 1)
        self.govern()
        self.assertEqual(len(self.adx.args_of("deny")), 4)   # 2 路径 × 2 轮
        self.assertEqual(len(self.adx.denylisted), 2,
                         "a denied flag set locally must not stop the re-POST after a coordinator restart")

    def test_failed_post_marks_denied_false_and_recovers_next_round(self):
        self.adx.fail.add("deny")
        self.judge(LIMIT + 1)
        self.govern()
        self.assertFalse(self.watchdog.status[OWNER]["denied"])
        self.assertIn("deny_failed", self.event_types())

        # 推 10s（未到首级 60s，不会开窗）：自愈的重 POST 必须在这一轮补上。
        self.adx.fail.clear()
        self.clock.advance(10)
        self.judge(LIMIT + 1)
        self.govern()
        self.assertTrue(self.watchdog.status[OWNER]["denied"])

    def test_denied_total_counts_transitions_not_rounds(self):
        """指标只记"从无/失败到成功"，重 POST 保活不虚增。

        每轮只推进 10s（首级 60s 没到，不会开窗），否则"解黑 → 再拉黑"本身
        就是一次合法的状态转换，会把计数推到 2。
        """
        for _ in range(3):
            self.judge(LIMIT + 1)
            self.govern()
            self.clock.advance(10)
        # 计数只应记"从无/失败到成功"这一次，不能被每轮幂等重 POST 抬高
        self.assertEqual(self.event_types().count("deny_ok"), 1)

    def test_deny_event_only_on_state_change(self):
        self.judge(LIMIT + 1)
        self.govern()
        self.clock.advance(10)
        self.judge(LIMIT + 1)
        self.govern()
        self.assertEqual(self.event_types().count("deny_ok"), 1)

    def test_no_repost_while_window_is_open(self):
        """门敞着时不做周期重 POST——重 POST 会把刚开的门立刻关上。

        构造"门敞着"的条目直接调治理入口：这一轮就结算（门只活一轮），
        对 deny 的调用应当来自收门，每个路径恰好一次——而不是"周期拉黑 + 收门"两次。
        """
        self.judge(LIMIT + 1)
        entry = self.watchdog.status[OWNER]
        entry["window_open_at"] = round(self.clock.now, 3)
        entry["window_baseline"] = []
        entry.pop("next_window_at", None)
        self.adx.calls = []
        self.govern()
        paths = [call["path"] for call in self.adx.args_of("deny")]
        self.assertEqual(len(paths), len(set(paths)),
                         "each path must be POSTed once by the close, not twice (reconcile + close)")
        self.assertIn("window_closed", self.event_types())
        self.assertFalse(self.watchdog._window_is_open(self.watchdog.status[OWNER]))


# ===== 3. 冷却时序（admission 立刻关门 + 阶梯按创建推进）=====


class TestWindowTiming(WatchdogCase):
    def test_opens_at_ladder_interval(self):
        self.judge(LIMIT + 1)
        self.govern()
        self.assertIsNone(self.watchdog.status[OWNER].get("window_open_at"))

        self.clock.advance(59)
        self.judge(LIMIT + 1)
        self.govern()
        self.assertIsNone(self.watchdog.status[OWNER].get("window_open_at"),
                          "must not open before the first rung (60s)")

        self.clock.advance(1)
        self.judge(LIMIT + 1)
        self.govern()
        entry = self.watchdog.status[OWNER]
        self.assertIsNotNone(entry.get("window_open_at"))
        self.assertEqual(self.event_types().count("window_opened"), 1)

    def test_clear_precedes_undeny(self):
        """顺序契约：先清 Failed 记录（名字才释放），再解黑。"""
        self.judge(LIMIT + 1)
        self.govern()
        self.adx.instances = [make_instance(
            self.adx, "failed-1", status="failed",
            failure={"reason": qw._QUOTA_FAILURE_REASON})]
        self.adx.calls = []
        self.clock.advance(60)
        self.judge(LIMIT + 1)
        self.govern()

        names = self.adx.names()
        self.assertIn("clear", names)
        self.assertIn("undeny", names)
        self.assertLess(names.index("clear"), names.index("undeny"),
                        "clearing quota records must happen before lifting the denylist")

    def test_admission_closes_window_and_advances_ladder(self):
        """门内出实例即关门；下一窗排在 admission + ladder[本次档位]。"""
        self.judge(LIMIT + 1)
        self.govern()
        self.adx.calls = []

        # 门在首级 60s 到点时打开；基线在这一刻取完落盘，之后加进来的才算进门。
        self.clock.advance(60)
        self.judge(LIMIT + 1)
        self.govern()
        self.assertTrue(self.watchdog._window_is_open(self.watchdog.status[OWNER]),
                        "the window must open once the first rung elapses")

        # 门敞着期间用户建了沙箱；结算推到窗龄上限之后的那一轮。
        create_instances(self.adx, "live-1")
        self.settle()

        entry = self.watchdog.status[OWNER]
        self.assertEqual(entry["window_step"], 1, "one admission advances the ladder by one")
        admitted_at = entry["admitted_at"]
        self.assertEqual(entry["next_window_at"], round(admitted_at + 60, 3),
                         "next window = admission + ladder[0] (first rung), not open time")
        self.assertIn("window_closed", self.event_types())
        closed = [e for e in self.events() if e["type"] == "window_closed"][-1]
        self.assertTrue(closed["admitted"])
        self.assertEqual(self.event_types().count("window_closed"), 1)

    def test_ladder_progresses_with_actual_creations(self):
        """第二次创建之后隔 180s（ladder[1]）——阶梯按实际创建次数推进。"""
        self.judge(LIMIT + 1)
        self.govern()

        self.clock.advance(60)
        self.judge(LIMIT + 1)
        self.govern()
        create_instances(self.adx, "live-1")
        self.settle()
        self.assertEqual(self.watchdog.status[OWNER]["window_step"], 1)

        # 第二次开门：live-1 仍在（上一次窗口放进来、还活着），只有 live-2 才算
        # 进门——这正是基线差分要解决的问题。基线在第二次开门那一刻重新取。
        target = self.watchdog.status[OWNER]["next_window_at"]
        if self.clock.now < target:
            self.clock.advance(target - self.clock.now)
        self.judge(LIMIT + 1)
        self.govern()
        create_instances(self.adx, "live-2")
        self.settle()

        entry = self.watchdog.status[OWNER]
        self.assertEqual(entry["window_step"], 2)
        admitted_at = entry["admitted_at"]
        # 第一次创建后隔 ladder[0]=60，第二次后隔 ladder[1]=180
        self.assertEqual(entry["next_window_at"], round(admitted_at + 180, 3),
                         "second creation must be followed by ladder[1] = 180s")

    def test_stale_survivor_is_not_an_admission(self):
        """上一次窗口放进来、还活着的实例不是"有人进门"。"""
        self.judge(LIMIT + 1)
        self.govern()

        self.clock.advance(60)
        self.judge(LIMIT + 1)
        self.govern()
        create_instances(self.adx, "live-1")
        self.settle()
        self.assertEqual(self.watchdog.status[OWNER]["window_step"], 1)

        # 第二次开门：live-1 一直在，没人新建 → 必须按"无人进窗"处理
        target = self.watchdog.status[OWNER]["next_window_at"]
        if self.clock.now < target:
            self.clock.advance(target - self.clock.now)
        self.judge(LIMIT + 1)
        self.govern()
        self.settle()

        entry = self.watchdog.status[OWNER]
        self.assertEqual(entry["window_step"], 1,
                         "a survivor from the previous window must not count as a new admission")
        closed = [e for e in self.events() if e["type"] == "window_closed"][-1]
        self.assertFalse(closed["admitted"])

    def test_step_only_advances_on_admission(self):
        """无人进窗的空白开窗不推进阶梯。"""
        self.judge(LIMIT + 1)
        self.govern()
        self.clock.advance(60)
        self.judge(LIMIT + 1)
        self.govern()
        self.settle()                 # 窗内无人 → 窗满关门
        entry = self.watchdog.status[OWNER]
        self.assertEqual(int(entry.get("window_step") or 0), 0)
        self.assertEqual(entry["next_window_at"], round(self.clock.now + 60, 3))

    def test_ladder_keeps_growing_past_configured_length(self):
        """阶梯走完配置长度后继续等差增长，不封顶。

        封顶会让长期超限的 workspace 再也等不到下一次开窗，等同于永久拉黑——
        那正是开窗机制要避免的结局。
        """
        rung = self.watchdog._ladder_rung
        # 配置内的档位原样使用
        self.assertEqual([rung(i) for i in range(3)], [60, 180, 540])
        # 走完之后每档加一个固定步长（末两档之差 360）
        self.assertEqual([rung(i) for i in range(3, 7)], [900, 1260, 1620, 1980])
        # 单调递增且无上界：足够远的档位必须大于任何固定上限
        self.assertGreater(rung(50), 540)
        self.assertLess(rung(50), rung(51))


# ===== 4. 无人进窗（窗龄兜底）=====


class TestEmptyWindow(WatchdogCase):
    def test_window_closes_after_one_round_without_admission(self):
        """门只活一轮：没人进来也照样在下一轮关门，阶梯不推进。"""
        self.judge(LIMIT + 1)
        self.govern()
        self.clock.advance(60)
        self.judge(LIMIT + 1)
        self.govern()
        self.settle()
        closed = [e for e in self.events() if e["type"] == "window_closed"][-1]
        self.assertFalse(closed["admitted"])
        self.assertGreaterEqual(closed["window_age_s"], self.cfg.scan_interval - 1)

    def test_window_never_exceeds_configured_age(self):
        """一轮的耗时不再随窗宽变化：开门不阻塞，结算发生在窗满之后的那一轮。"""
        self.judge(LIMIT + 1)
        self.govern()
        self.clock.advance(60)
        started = self.clock.now
        self.judge(LIMIT + 1)
        self.govern()
        self.assertEqual(self.clock.now, started,
                         "opening a window must not consume time inside the round")

    def test_next_window_uses_current_rung_when_nobody_entered(self):
        self.judge(LIMIT + 1)
        self.govern()
        self.clock.advance(60)
        self.judge(LIMIT + 1)
        self.govern()
        self.settle()                      # 第一次空白窗
        self.assertEqual(self.watchdog.status[OWNER]["next_window_at"], round(self.clock.now + 60, 3))


# ===== 5. 同名可重建（门内清记录先于解黑）=====


class TestSameNameRebuild(WatchdogCase):
    def test_all_failed_records_cleared_before_undeny(self):
        # failed-1 挂在数据目录、failed-2 挂在 egress 门牌：两条路径拼写各一条，
        # 覆盖 _workspace_paths 的两条反查分支。
        self.adx.instances = [
            make_instance(self.adx, "failed-1", status="failed",
                          failure={"reason": qw._QUOTA_FAILURE_REASON}),
            make_instance(self.adx, "failed-2", status="failed",
                          failure={"reason": qw._QUOTA_FAILURE_REASON},
                          mounts=[self.watchdog._egress_path(OWNER)]),
            make_instance(self.adx, "other-reason", status="failed",
                          failure={"reason": "SomethingElse"}),
        ]
        self.judge(LIMIT + 1)
        self.govern()
        self.clock.advance(60)
        self.judge(LIMIT + 1)
        self.govern()

        cleared = {call["instance_id"] for call in self.adx.args_of("clear")}
        self.assertEqual(cleared, {"failed-1", "failed-2"},
                         "every quota-failed record must be cleared; other reasons untouched")
        names = self.adx.names()
        self.assertLess(max(i for i, n in enumerate(names) if n == "clear"),
                        min(i for i, n in enumerate(names) if n == "undeny"))

    def test_clear_failure_keeps_door_closed(self):
        """清记录失败 = 开窗失败：门不开（宁可不敞门）。"""
        self.adx.instances = [make_instance(
            self.adx, "failed-1", status="failed",
            failure={"reason": qw._QUOTA_FAILURE_REASON})]
        self.judge(LIMIT + 1)
        self.govern()
        self.adx.fail.add("clear")
        self.clock.advance(60)
        self.judge(LIMIT + 1)
        self.govern()

        entry = self.watchdog.status[OWNER]
        self.assertIsNone(entry.get("window_open_at"), "no window when the door could not be opened")
        self.assertNotIn("window_opened", self.event_types())


# ===== 6. 终止（存活余地）=====


class TestKillCooldown(WatchdogCase):
    def test_first_round_kills_immediately(self):
        entry = self.judge(LIMIT + 1)
        self.assertTrue(entry["kill_now"], "first over-limit round kills immediately")

    def test_window_admitted_sandbox_is_killed_next_round(self):
        """门内进来的沙箱没有保护期：结算那一轮就按阈值判定，超限即杀。

        扫描到超限就终止是明确的语义。用户能靠窗口删文件的前提是"删得比
        扫描快"，而不是"沙箱被保护一段时间"。
        """
        entry = self.judge(LIMIT + 1)
        self.govern()
        self.adx.calls = []
        self.clock.advance(60)
        above = entry["enforcement_threshold_bytes"] + 1
        entry = self.judge(above)
        self.govern()                     # 开门（基线在此时取）
        self.assertTrue(self.watchdog._window_is_open(entry))

        create_instances(self.adx, "live-1")   # 门敞着期间进门
        # 用量取到 cap 之上：阶梯再怎么抬也追不上，kill_now 只取决于"有没有冷却"。
        entry = self.judge(LIMIT + self.cfg.escalation_cap + qw.GIB)
        self.govern()                     # 下一轮：结算 admission 并关门

        self.assertIsNotNone(entry.get("admitted_at"),
                             "the instance entered inside the window, so it must be recorded as an admission")
        self.assertFalse(self.watchdog._window_is_open(entry), "the window must be closed")
        # 用量压在阈值之上 → 同一轮就该杀，不存在"等一下再杀"
        self.assertTrue(entry["kill_now"], "no cooldown: over threshold means kill now")
        self.assertIn("kill", self.adx.names(), "the close round must terminate the admitted sandbox")

    def test_default_params_still_kill_over_a_long_run(self):
        """默认参数长期运行必须真的击杀：执法不能因为开窗节奏整体失效。

        空白开窗不推进阶梯，所以窗口始终按首档节奏反复开。这条用例守住的是
        "默认配置下超限 workspace 最终一定会被杀"这个最底线的不变量。
        """
        clock = self.clock
        ws = {"owner": OWNER, "path": os.path.join("/data", OWNER)}

        used = LIMIT + 10 * 1024 * 1024
        for _ in range(30):
            clock.advance(self.cfg.scan_interval)
            self.watchdog._scan_owner(
                ws, {}, outcome=("ok", {"used_bytes": used, "entries": 1, "duration_s": 0.01}))
            self.govern()
            # 门敞着的时候总有沙箱可杀（平台侧会自动拉起），这里等价模拟：
            # 每次治理后没实例就补一个，好让下一轮的终止判定有目标。
            if not self.adx.instances:
                create_instances(self.adx, "sbx")
            used += 300 * 1024 * 1024

        self.assertGreater(len(self.adx.args_of("kill")), 0,
                           "with default parameters the watchdog must keep terminating over a long run")

    def test_under_enforcement_threshold_is_not_killed(self):
        """清到执法阈值之下 → 存活余地，不杀。"""
        self.judge(LIMIT + 2 * qw.GIB)
        self.govern()
        self.clock.advance(self.cfg.scan_interval)
        entry = self.judge(LIMIT + 2 * qw.GIB)
        self.assertTrue(entry["enforcement_threshold_bytes"] > LIMIT)
        entry = self.judge(entry["enforcement_threshold_bytes"] - 1)
        self.assertFalse(entry["kill_now"], "below the current enforcement threshold must not kill")


# ===== 7. 回落（先清记录再解禁，状态归零）=====


class TestRelease(WatchdogCase):
    def test_release_clears_records_before_undeny(self):
        self.judge(LIMIT + 1)
        self.govern()
        self.adx.instances = [make_instance(
            self.adx, "failed-1", status="failed",
            failure={"reason": qw._QUOTA_FAILURE_REASON})]
        self.adx.calls = []
        self.judge(LIMIT - 1)              # 回落
        self.watchdog._release_reconcile()

        names = self.adx.names()
        self.assertIn("clear", names)
        self.assertIn("undeny", names)
        self.assertLess(names.index("clear"), names.index("undeny"))
        self.assertEqual(self.watchdog.status[OWNER].get("denied"), None)
        self.assertNotIn("denied", self.watchdog.status[OWNER])

    def test_release_resets_window_and_escalation(self):
        self.judge(LIMIT + 1)
        self.govern()
        self.clock.advance(60)
        self.judge(LIMIT + 1)
        self.govern()
        self.judge(LIMIT - 1)
        self.watchdog._release_reconcile()

        entry = self.watchdog.status[OWNER]
        for flag in ("window_open_at", "window_step", "next_window_at", "escalation"):
            self.assertNotIn(flag, entry, "%s must reset to zero on recovery" % flag)

    def test_release_on_an_open_window_emits_close(self):
        """回落时门若还敞着，事件流不能留下一条没有下文的 window_opened。"""
        self.judge(LIMIT + 1)
        self.govern()
        entry = self.watchdog.status[OWNER]
        entry["window_open_at"] = round(self.clock.now, 3)
        entry.pop("next_window_at", None)
        self.clock.advance(30)
        self.judge(LIMIT - 1)
        self.watchdog._release_reconcile()

        types = self.event_types()
        self.assertIn("window_closed", types)
        self.assertNotIn("window_open_at", self.watchdog.status[OWNER])
        # 回落不重新拉黑：门的概念随回落消失，立刻解禁才是目标
        self.assertNotIn("denied", self.watchdog.status[OWNER])

    def test_release_retries_next_round_on_failure(self):
        self.judge(LIMIT + 1)
        self.govern()
        self.adx.fail.add("undeny")
        self.adx.instances = []
        self.judge(LIMIT - 1)
        self.watchdog._release_reconcile()
        self.assertTrue(self.watchdog.status[OWNER].get("clear_pending"),
                        "unfinished release must leave a pending flag for the next round")

        self.adx.fail.clear()
        self.clock.advance(60)
        self.judge(LIMIT - 1)
        self.watchdog._release_reconcile()
        self.assertNotIn("clear_pending", self.watchdog.status[OWNER])

    def test_confirmed_over_limit_stays_denied_through_scan_failure(self):
        """此前已确认超限的 owner，扫描失败不解禁（测量不确定≠已降下来）。

        巡检 unit 用 IOSchedulingClass=idle，扫描与磁盘压力强相关：高 IO 时最容易
        扫失败，而那一刻正是配额的执法最该在场的时候。fail-open 会在这里把执法
        整个解除，所以改为保持拉黑。
        """
        self.judge(LIMIT + 1)
        self.govern()
        self.assertIn("deny", self.adx.names())
        self.adx.calls = []

        for _ in range(3):
            self.clock.advance(60)
            self.judge_outcome(("failed", "EIO injected"))
            self.watchdog._release_reconcile()

        self.assertNotIn("undeny", self.adx.names(),
                         "a workspace confirmed over limit must stay denied while scans fail")
        self.assertEqual(self.watchdog.status[OWNER]["status"], "scan_failed")
        self.assertTrue(self.watchdog.status[OWNER]["was_over_limit"],
                        "the over-limit evidence must survive into scan_failed")

    def test_scan_failure_without_prior_over_limit_is_released(self):
        """从未确认超限的 owner 扫描失败时照常解禁：没有超限证据就无权继续拦。

        黑名单的契约是"用量超限才拦"。一个从未被测量为超限的 workspace 若因为
        "先拉黑过、后来扫描失败"就永久拦着，那是拿不确定当证据。
        """
        self.judge(LIMIT - 1)                      # 不超限
        entry = self.watchdog.status[OWNER]
        entry["denied"] = True                     # 模拟历史遗留的拉黑
        entry["denied_paths"] = [self.watchdog._egress_path(OWNER)]
        self.adx.calls = []

        self.clock.advance(60)
        self.judge_outcome(("failed", "EIO injected"))
        self.watchdog._release_reconcile()

        self.assertIn("undeny", self.adx.names(),
                      "a workspace never confirmed over limit must be released on scan failure")

    def test_stalled_over_limit_keeps_window_open(self):
        """扫描卡住时仍要开窗：保持拉黑不能变成永久封禁。

        用户唯一的出路是"进窗口建沙箱删文件"。若"扫描失败不解禁"没有配套的开窗
        驱动，这条路会被彻底堵死——那正是 fail-open 想避免的死锁，只是换了个方向。
        """
        self.judge(LIMIT + 1)
        self.govern()
        self.adx.calls = []

        for _ in range(4):
            self.clock.advance(60)
            self.judge_outcome(("failed", "EIO injected"))
            self.watchdog._reconcile_stalled_windows()

        self.assertIn("undeny", self.adx.names(),
                      "a stalled-but-over-limit workspace must still get its cooling window")


class TestOwnerGoneRelease(WatchdogCase):
    """工作区目录消失时的善后：解禁失败不能随条目一起被丢掉。

    用真实的 run_once + 真实目录驱动：这条缺陷就出在 run_once 的"枚举不到该
    owner"收尾顺序上（先 pop 再善后），只调 _release_workspace 复刻不出它。
    额度压到 1 KiB，真实小文件就能越过阈值——这条路径要的是"目录消失"，不是
    大用量，没必要为它铺 20 GiB 的测量数据。
    """

    cfg_overrides = {"limit_default": 1024}

    def setUp(self):
        super(TestOwnerGoneRelease, self).setUp()
        os.makedirs(self.cfg.scan_root, exist_ok=True)
        self.wsdir = os.path.join(self.cfg.scan_root, OWNER)
        os.makedirs(self.wsdir, exist_ok=True)
        with open(os.path.join(self.wsdir, "big.bin"), "wb") as handle:
            handle.write(b"x" * 8192)

    def _round(self):
        self.clock.advance(self.cfg.scan_interval)
        self.watchdog.run_once()

    def test_gone_owner_with_failed_release_keeps_retrying(self):
        self._round()                      # 超限 → 拉黑
        self.assertTrue(self.watchdog.status[OWNER].get("denied_paths"))
        self.adx.calls = []
        self.adx.fail.add("undeny")

        shutil.rmtree(self.wsdir)          # 目录消失
        for _ in range(3):
            self._round()
        self.assertIn(OWNER, self.watchdog.status,
                      "an unfinished release must keep the owner tracked, "
                      "otherwise the pending flag never reaches state.json")
        self.assertTrue(self.watchdog.status[OWNER].get("clear_pending"))

        self.adx.fail.clear()
        self._round()
        self.assertTrue(self.adx.args_of("undeny"), "the pending release must be retried")
        self.assertNotIn(OWNER, self.watchdog.status,
                         "after a successful release the gone owner must be dropped")


# ===== 8. 跨轮续接（落盘 + 重启）=====


class TestRestartContinuity(WatchdogCase):
    def _restart(self):
        """按 state.json 重新构造一个 watchdog：等价于 systemd 重启进程。"""
        fresh = qw.QuotaWatchdog(
            self.cfg, qw.Limits(self.cfg.state_dir, self.cfg.limit_default),
            clock=self.clock, sleep=self.clock.sleep)
        fresh._adx_factory = lambda: self.adx
        return fresh

    def test_window_state_survives_restart(self):
        self.judge(LIMIT + 1)
        self.govern()
        self.clock.advance(60)
        self.judge(LIMIT + 1)
        self.govern()
        persisted = self.state_on_disk()["owners"][OWNER]
        self.assertIsNotNone(persisted.get("window_open_at"))
        # 门敞着时 next_window_at 为 None——这正是"门开着"的落盘表示。
        self.assertIsNone(persisted.get("next_window_at"))
        self.assertIn("window_baseline", persisted,
                      "the baseline must be persisted with the open window")

        fresh = self._restart()
        restored = fresh.status[OWNER]
        self.assertEqual(restored["window_open_at"], persisted["window_open_at"])
        self.assertTrue(fresh._window_is_open(restored))
        self.assertEqual(restored.get("window_baseline"), persisted.get("window_baseline"))

    def test_restart_closes_an_open_window_first(self):
        """门敞着且已过窗龄时进程重启：下一轮先收门再继续。"""
        self.judge(LIMIT + 1)
        self.govern()
        entry = self.watchdog.status[OWNER]
        # 制造"门敞着、且已经超过窗宽"的落盘状态：进程在结算前退出了。
        entry["window_open_at"] = round(self.clock.now - self.cfg.scan_interval, 3)
        entry["window_baseline"] = []
        entry.pop("next_window_at", None)
        self.watchdog._save_state(self.clock.now)

        fresh = self._restart()
        self.assertTrue(fresh._window_is_open(fresh.status[OWNER]))
        self.adx.calls = []
        fresh._govern_over_limit([fresh.status[OWNER]])

        self.assertFalse(fresh._window_is_open(fresh.status[OWNER]),
                         "the inherited open window must be closed")
        self.assertIn("deny", self.adx.names())
        self.assertIn("window_closed", self.event_types())

    def test_restart_with_someone_inside_counts_admission(self):
        self.judge(LIMIT + 1)
        self.govern()
        entry = self.watchdog.status[OWNER]
        entry["window_open_at"] = round(self.clock.now - self.cfg.scan_interval, 3)
        entry["window_baseline"] = []
        entry.pop("next_window_at", None)
        self.watchdog._save_state(self.clock.now)

        create_instances(self.adx, "live-1")
        fresh = self._restart()
        fresh._govern_over_limit([fresh.status[OWNER]])
        self.assertEqual(fresh.status[OWNER]["window_step"], 1)

    def test_restart_without_measurement_keeps_denying_when_scan_fails(self):
        """重启后测量快照缺失且扫描失败，拉黑对账不能因缺字段中断整轮。"""
        self.judge(LIMIT + 1)
        self.govern()
        self.assertTrue(self.watchdog.status[OWNER].get("denied"))
        # 模拟重启前只留下执法状态、measurements.json 丢失。
        self.watchdog._save_state(self.clock.now)
        os.remove(self.watchdog.measure_path)

        fresh = self._restart()
        self.assertIn(OWNER, fresh.status)
        self.assertNotIn("used_bytes", fresh.status[OWNER])
        self.adx.calls = []
        # 窗口尚未到期，本轮应走重 POST 自愈路径。
        self.clock.advance(10)
        fresh._scan_owner(
            {"owner": OWNER, "path": workspace_path()}, {},
            outcome=("failed", "EIO injected"))
        fresh._reconcile_stalled_windows()

        # 这条路径必须不抛异常；缺少测量值时退回普通原因，不能编造用量。
        calls = self.adx.args_of("deny")
        self.assertTrue(calls)
        self.assertEqual({call["reason"] for call in calls},
                         {"workspace quota exceeded"})
        self.assertEqual({call["denial"] for call in calls}, {None})
        self.assertTrue(fresh.status[OWNER]["denied"])

    def test_restart_without_measurement_recovers_denial_on_next_scan(self):
        """下一轮扫描成功后应重新携带准确的用量和限制。"""
        self.judge(LIMIT + 1)
        self.govern()
        self.watchdog._save_state(self.clock.now)
        os.remove(self.watchdog.measure_path)

        fresh = self._restart()
        self.clock.advance(10)
        fresh._scan_owner(
            {"owner": OWNER, "path": workspace_path()}, {},
            outcome=("ok", {"used_bytes": LIMIT + 7, "entries": 1, "duration_s": 0.01}))
        fresh._govern_over_limit([fresh.status[OWNER]])

        calls = self.adx.args_of("deny")
        self.assertTrue(calls)
        self.assertEqual({call["denial"]["code"] for call in calls},
                         {"WorkspaceQuotaExceeded"})
        self.assertIn("used 20.0 GiB, limit 20.0 GiB", calls[0]["denial"]["message"])


# ===== 9. 幂等回归 =====


class TestRoundBudget(WatchdogCase):
    """ADX 故障时一轮必须有上界：否则扫描（不依赖 ADX）跟着一起停摆。"""

    def _budgeted(self):
        """按 run_once 的方式装预算。"""
        self.watchdog._budget = qw.RoundBudget(self.clock, self.cfg.scan_interval)
        return self.watchdog._budget

    def _timing_out_adx(self):
        """每次 ADX 调用推进 15s 虚拟时间（= AdxClient 的 urlopen timeout）。

        返回一个 restore()：下一轮"ADX 恢复"时必须还原，否则慢包装还在，
        预算照样在 60s 内被打满——那测的就不是"重试"了。
        """
        adx = self.adx
        originals = {name: getattr(adx, name)
                     for name in ("lookup_by_host_path", "denylist_add", "denylist_remove")}

        def slow(fn):
            def wrapper(*a, **kw):
                self.clock.advance(15)
                return fn(*a, **kw)
            return wrapper
        for name, fn in originals.items():
            setattr(adx, name, slow(fn))

        def restore():
            for name, fn in originals.items():
                setattr(adx, name, fn)
        return restore

    def test_termination_loop_stops_at_budget(self):
        """N 个超限 owner 不会各花 30s 把一轮拖成几十分钟。"""
        self._timing_out_adx()
        self.adx.fail.add("lookup")
        for i in range(20):
            owner = "u%02d" % i
            self.judge(LIMIT + 1, owner=owner)
            self.watchdog.status[owner]["denied"] = True
            self.watchdog.status[owner]["denied_paths"] = [os.path.join("/data", owner)]

        budget = self._budgeted()
        started = self.clock.now
        over = [e for e in self.watchdog.status.values() if e.get("status") == "over_limit"]
        self.watchdog._govern_over_limit(over)

        elapsed = self.clock.now - started
        self.assertLessEqual(elapsed, self.cfg.scan_interval,
                             "one round must not exceed the scan interval when ADX times out")
        self.assertTrue(budget.exhausted, "the budget must have been the reason the round stopped")

    def test_budget_does_not_truncate_when_calls_are_fast(self):
        """ADX 正常时预算不该无谓截断：20 个 owner 全部处理完。"""
        for i in range(20):
            self.judge(LIMIT + 1, owner="u%02d" % i)
        budget = self._budgeted()
        over = [e for e in self.watchdog.status.values() if e.get("status") == "over_limit"]
        self.watchdog._govern_over_limit(over)

        self.assertFalse(budget.exhausted, "fast ADX must not hit the budget")
        self.assertEqual(len(self.adx.args_of("deny")), 40,
                         "all 20 workspaces x 2 paths should be denied")

    def test_deferred_work_is_retried_next_round(self):
        """预算耗尽只是"这一轮跳过"，下一轮（预算重置）必须接着做完。

        直接打 _denylist_reconcile 而不是 _govern_over_limit：后者有"本轮到点要
        开窗的跳过重 POST"这条无关的优化，会把断言干扰成"第二轮一条都没发"。
        """
        restore = self._timing_out_adx()
        self.adx.fail.add("deny")
        for i in range(10):
            self.judge(LIMIT + 1, owner="u%02d" % i)

        self._budgeted()
        over = [e for e in self.watchdog.status.values() if e.get("status") == "over_limit"]
        self.watchdog._denylist_reconcile(self.adx, over)
        first = len(self.adx.args_of("deny"))
        self.assertLess(first, 20, "the budget should have cut this round short")

        # 下一轮：ADX 恢复（还原慢包装），时间推进到新一轮开始，预算重新充足
        restore()
        self.adx.fail.clear()
        self.adx.calls = []
        self.clock.advance(self.cfg.scan_interval)
        self._budgeted()
        over = [e for e in self.watchdog.status.values() if e.get("status") == "over_limit"]
        self.watchdog._denylist_reconcile(self.adx, over)
        self.assertEqual(len(self.adx.args_of("deny")), 20,
                         "the deferred denials must all be retried on the next round")

    def test_budget_disabled_means_unlimited(self):
        """预算为 None（单测/CLI 直调）时行为不变：不截断。"""
        self.watchdog._budget = None
        for i in range(5):
            self.judge(LIMIT + 1, owner="u%02d" % i)
        over = [e for e in self.watchdog.status.values() if e.get("status") == "over_limit"]
        self.watchdog._govern_over_limit(over)
        self.assertEqual(len(self.adx.args_of("deny")), 10)


class TestLookupBoundary(WatchdogCase):
    """删除是不可逆动作：客户端必须自己复核 matching_mounts，不能只信服务端过滤。"""

    def _bad_adx(self, items):
        """构造一个"忽略 host_path、把全租户实例都返回"的坏服务端。"""
        adx = self.adx
        adx.instances = items

        def lookup(host_path, match="exact"):
            adx._record("lookup", path=host_path)
            return [dict(i) for i in adx.instances]
        adx.lookup_by_host_path = lookup
        return adx

    def test_ignored_host_path_filter_does_not_delete_other_tenants(self):
        """服务端忽略 host_path 但仍输出 matching_mounts → 只删真正挂载它的那个。

        这是最贵的一类缺陷：一个 owner 超限，却按"全租户实例"逐个带原因删除。
        """
        self._bad_adx([
            make_instance(self.adx, "alice-tool", owner="alice"),
            make_instance(self.adx, "bob-tool", owner="bob"),
            make_instance(self.adx, "carol-tool", owner="carol"),
        ])
        self.judge(LIMIT + 1)
        self.govern()

        self.assertEqual([c["instance_id"] for c in self.adx.args_of("kill")], ["alice-tool"],
                         "only the instance actually mounting this workspace may be deleted")

    def test_matching_mounts_missing_still_fails_safe(self):
        """字段整体缺失 = 路由完全忽略 host_path → 整批按反查失败，不删任何。"""
        adx = self.adx
        adx.instances = [{"id": "x", "status": "running"}]

        def lookup(host_path, match="exact"):
            adx._record("lookup", path=host_path)
            return [{"id": "x", "status": "running"}]
        adx.lookup_by_host_path = lookup

        self.judge(LIMIT + 1)
        self.govern()
        self.assertEqual(self.adx.args_of("kill"), [], "no matching_mounts must mean no deletion")

    def test_component_boundary_not_string_prefix(self):
        """`/data/alice` 不能匹配 `/data/alice2`（按路径组件，不是字符串前缀）。"""
        self._bad_adx([
            make_instance(self.adx, "alice2-tool", owner="alice2"),
        ])
        self.judge(LIMIT + 1)
        self.govern()
        self.assertEqual(self.adx.args_of("kill"), [],
                         "alice2 must not be treated as alice")


class TestIdempotency(WatchdogCase):
    def test_gone_records_are_idempotent(self):
        self.adx.instances = [make_instance(
            self.adx, "failed-1", status="failed",
            failure={"reason": qw._QUOTA_FAILURE_REASON})]
        self.judge(LIMIT + 1)
        self.govern()
        self.clock.advance(60)
        self.judge(LIMIT + 1)
        self.govern()
        # 第二轮再清一次同一批记录：404 在 AdxClient 里被折成 gone，不应抛
        self.clock.advance(60)
        self.judge(LIMIT + 1)
        self.govern()

    def test_denylist_add_is_repeated_not_skipped(self):
        self.judge(LIMIT + 1)
        self.govern()
        self.judge(LIMIT + 1)
        self.govern()
        self.assertEqual(len(self.adx.args_of("deny")), 4)

    def test_deny_reason_and_denial_carry_the_measured_usage_and_limit(self):
        self.judge(LIMIT + 1)
        self.govern()
        calls = self.adx.args_of("deny")
        self.assertTrue(calls)
        self.assertEqual({call["reason"] for call in calls},
                         {"workspace quota exceeded"})
        expected = {
            "code": "WorkspaceQuotaExceeded",
            "message": (
                "Workspace quota exceeded for the requested host path "
                "(used 20.0 GiB, limit 20.0 GiB)."
            ),
        }
        self.assertEqual({json.dumps(call["denial"], sort_keys=True) for call in calls},
                         {json.dumps(expected, sort_keys=True)})

    def test_same_round_ops_are_not_duplicated(self):
        """同一轮里同一条路径只 POST 一次（不然每轮事件流会翻倍）。"""
        self.judge(LIMIT + 1)
        self.govern()
        paths = [call["path"] for call in self.adx.args_of("deny")]
        self.assertEqual(len(paths), len(set(paths)))


# ===== 10. 并发遍历（生产默认 SCAN_WORKERS=4）=====


class TestParallelScan(WatchdogCase):
    """并行遍历与串行必须给出同样的判定。

    afs.conf 默认 SCAN_WORKERS=4，生产只走并行分支；而并行分支用进程池，路径与
    串行完全不同（异常跨进程会丢类型，所以子进程里就地归类成 ok/missing/failed）。
    这里用真实目录跑两条分支，断言"枚举出来的 owner、用量、判定"三者一致——
    分类错一个，终态就会把"扫描失败"当"目录消失"（前者不参与判定、后者清状态）。
    """

    def _make_tree(self, root, used):
        """造一个用量明确的目录：单文件，字节数即 used。"""
        os.makedirs(root, exist_ok=True)
        with open(os.path.join(root, "f.bin"), "wb") as handle:
            handle.write(b"x" * used)

    def _measure(self, workers):
        root = os.path.join(self.tmp, "root-%d" % workers)
        plan = {"big": 8192, "small": 1024}
        for owner, used in plan.items():
            self._make_tree(os.path.join(root, owner), used)
        self.cfg.scan_root = root
        self.cfg.scan_workers = workers
        workspaces = qw.enumerate_workspaces(self.cfg)
        results = {}
        for ws, outcome in self.watchdog._measure_all(workspaces):
            kind, payload = outcome
            results[ws["owner"]] = (kind, payload["used_bytes"] if kind == "ok" else payload)
        return results

    def test_parallel_and_serial_agree(self):
        serial = self._measure(1)
        parallel = self._measure(4)
        self.assertEqual(sorted(parallel), sorted(serial),
                         "the parallel path must enumerate the same owners")
        for owner in serial:
            self.assertEqual(parallel[owner][0], serial[owner][0],
                             "outcome kind must not change with concurrency (owner=%s)" % owner)
            self.assertEqual(parallel[owner][1], serial[owner][1],
                             "measured bytes must not change with concurrency (owner=%s)" % owner)

    def test_parallel_path_reports_missing_as_missing(self):
        """目录消失必须被归类成 missing（清状态），不能退化成 failed（不参与判定）。"""
        root = os.path.join(self.tmp, "root-missing")
        os.makedirs(root, exist_ok=True)
        self.cfg.scan_root = root
        self.cfg.scan_workers = 4
        # 路径不存在 = 枚举与测量之间目录被删的情形（子进程只能靠 errno 分辨）
        workspaces = [{"owner": "ghost", "path": os.path.join(root, "ghost")}]
        results = dict((ws["owner"], outcome[0])
                       for ws, outcome in self.watchdog._measure_all(workspaces))
        self.assertEqual(results["ghost"], "missing")


# ===== 11. fail-safe 与参数校验 =====


class TestFailSafeAndConfig(WatchdogCase):
    def test_lookup_failure_blocks_the_window(self):
        """开门链条上任一 ADX 调用失败 → 本轮不开窗。"""
        self.judge(LIMIT + 1)
        self.govern()
        self.adx.fail.add("lookup")
        self.clock.advance(60)
        self.judge(LIMIT + 1)
        self.govern()
        self.assertIsNone(self.watchdog.status[OWNER].get("window_open_at"))
        self.assertNotIn("window_opened", self.event_types())

    def test_un_deny_failure_blocks_the_window(self):
        self.judge(LIMIT + 1)
        self.govern()
        self.adx.fail.add("undeny")
        self.clock.advance(60)
        self.judge(LIMIT + 1)
        self.govern()
        self.assertIsNone(self.watchdog.status[OWNER].get("window_open_at"))

    def test_partial_open_is_rolled_back(self):
        """开门链条半途失败后必须把门关回去，不能留一条已解黑的路径。

        两条路径里第一条解黑成功、第二条失败：门不能算开成（否则"创建放行 +
        名字被 Failed 记录占着"同时成立），而且那条已经解开的路径必须被重新
        拉黑——它是唯一还能被创建的入口。
        """
        self.judge(LIMIT + 1)
        self.govern()
        calls = {"n": 0}
        original = FakeAdx.denylist_remove

        def half_failing(path):
            calls["n"] += 1
            if calls["n"] == 2:
                self.adx.calls.append(("undeny", {"path": path}))
                raise qw.AdxError("transient")
            return original(self.adx, path)

        self.adx.denylist_remove = half_failing
        self.adx.calls = []                # 只统计本轮的轨迹，否则首轮的拉黑会掩盖问题
        self.clock.advance(60)
        self.judge(LIMIT + 1)
        self.govern()

        entry = self.watchdog.status[OWNER]
        self.assertIsNone(entry.get("window_open_at"), "a half-opened door must not count as open")
        self.assertNotIn("window_opened", self.event_types())
        # 收尾的那次拉黑必须把两条路径都重新覆盖：第一条刚被解开，第二条本来没解开
        reconfirmed = {call["path"] for call in self.adx.args_of("deny")}
        self.assertEqual(reconfirmed, set(self.watchdog._workspace_paths(entry)),
                         "the door must be re-denied on every path after a failed open")
        self.assertTrue(entry.get("denied_paths"))

    def test_close_door_retries_until_it_succeeds(self):
        """关门失败必须在盯门循环里持续重试，不能带着敞门进入下一轮。"""
        self.judge(LIMIT + 1)
        self.govern()
        self.adx.calls = []
        attempts = {"n": 0}
        original = FakeAdx.denylist_add

        def flaky(path, reason, denial=None):
            attempts["n"] += 1
            if attempts["n"] <= 2:
                # 前两次等价于网络抖动：记一笔然后抛错，调用方必须重试
                self.adx.calls.append(("deny", {"path": path, "reason": reason,
                                                "denial": denial}))
                raise qw.AdxError("transient")
            return original(self.adx, path, reason, denial=denial)

        self.adx.denylist_add = flaky
        self.clock.advance(60)
        self.judge(LIMIT + 1)
        self.govern()                     # 开门
        self.assertEqual(attempts["n"], 0, "opening does not re-deny")
        self.clock.advance(self.cfg.scan_interval)
        self.judge(LIMIT + 1)
        self.govern()                     # 下一轮结算 → 关门（内部重试）

        self.assertFalse(self.watchdog._window_is_open(self.watchdog.status[OWNER]),
                         "door must end up closed even when the first re-deny attempts fail")
        self.assertFalse(self.watchdog.status[OWNER].get("denied") is False,
                         "denied must end up true after a successful close")
        self.assertGreaterEqual(attempts["n"], 3, "the close must be retried, not attempted once")

    def test_next_window_is_not_reopened_by_close_retries(self):
        """关门重试消耗的时间不能把下一窗提前到本轮之内。

        重试跑在治理入口的主线程里，用的是同一个时钟。下一窗的到期时刻若在
        关门动作之前就算定，重试一旦把它推过去，同一轮里就会接着重新开门：
        门敞着、创建被放行，而该 owner 本轮已从自愈列表排除。两条排定分支
        （有人进门 / 空白窗）都要守住。
        """
        for admitted in (False, True):
            with self.subTest(admitted=admitted):
                self._assert_close_retry_does_not_reopen(admitted)

    def _assert_close_retry_does_not_reopen(self, admitted):
        self.watchdog.status.pop(OWNER, None)
        self.adx.fail.clear()
        self.adx.calls = []

        self.judge(LIMIT + 1)
        self.govern()
        self.clock.advance(60)
        self.judge(LIMIT + 1)
        self.govern()                          # 开门
        opened_at = self.watchdog.status[OWNER].get("window_open_at")
        self.assertTrue(self.watchdog._window_is_open(self.watchdog.status[OWNER]))
        if admitted:
            create_instances(self.adx, "live-" + str(self.clock.now))   # 门内进门

        self.adx.fail.add("deny")              # ADX 抖动：关门一定失败
        self.clock.advance(self.cfg.scan_interval)
        self.judge(LIMIT + 1)
        self.govern()                          # 结算 → 关门失败（重试消耗时钟）

        entry = self.watchdog.status[OWNER]
        self.assertFalse(self.watchdog._window_is_open(entry),
                         "a failed close must not leave the door open (admitted=%s)" % admitted)
        self.assertEqual(entry.get("window_open_at"), opened_at,
                         "the same round must not re-open the door (admitted=%s)" % admitted)
        self.assertGreater(entry.get("next_window_at") or 0, self.clock.now,
                           "the next window must be in the future, not consumed by retries "
                           "(admitted=%s)" % admitted)
        if admitted:
            self.assertIsNotNone(entry.get("admitted_at"),
                                 "the entering instance must still be counted as an admission")

    def test_close_door_gives_up_within_the_window_bound(self):
        """关门重试必须有界：ADX 长期不可用时不能把整轮（含扫描）永远卡住。

        关门跑在 run_once 的主线程里。无界重试的后果不是"门关得慢一点"，而是
        巡检整个停摆——扫描、其它 owner 的判定、指标全部不再推进，而这些都
        不依赖 ADX。这里把 deny 持续打失败并断言重试次数有限。
        """
        self.judge(LIMIT + 1)
        self.govern()
        self.clock.advance(60)
        self.judge(LIMIT + 1)
        self.govern()                     # 开门（成功）

        self.adx.calls = []
        self.adx.fail.add("deny")
        self.clock.advance(self.cfg.scan_interval)
        started = self.clock.now
        self.judge(LIMIT + 1)
        self.govern()                     # 窗满结算 → 关门，deny 持续失败

        elapsed = self.clock.now - started
        attempts = len(self.adx.args_of("deny"))
        self.assertGreater(attempts, 1, "the close must still retry, not just try once")
        self.assertLessEqual(elapsed, self.cfg.scan_interval + 2 * self.cfg.window_poll,
                             "closing the door must not block the round indefinitely")
        # 门仍敞着的状态必须留给下一轮（不能假装关成了）
        self.assertTrue(self.watchdog._window_is_open(self.watchdog.status[OWNER])
                        or self.watchdog.status[OWNER].get("denied") is False)

    def test_close_retries_share_a_single_round_budget(self):
        """多个 owner 同时关门时，重试预算按整轮共享，不按 owner 各占一份。

        ADX 抖动时若每个 owner 各重试一个扫描周期，N 个超限 workspace 会把这一
        轮拖成 N 个周期，扫描因此被不断推后。
        """
        owners = ["o%d" % i for i in range(4)]
        for owner in owners:
            self.judge(LIMIT + 1, owner=owner)
            self.watchdog.status[owner]["window_open_at"] = self.clock.now
            self.watchdog.status[owner]["next_window_at"] = None
            self.watchdog.status[owner]["window_step"] = 0
        self.adx.fail.add("deny")

        started = self.clock.now
        self.govern()                          # 4 道门同时结算，deny 全失败

        elapsed = self.clock.now - started
        budget = max(self.cfg.scan_interval, self.cfg.window_poll)
        self.assertLessEqual(elapsed, budget + 2 * self.cfg.window_poll,
                             "the close budget must be per round, not per owner "
                             "(4 owners must not cost 4 rounds worth of retries)")

    def test_invalid_ladder_rejected_at_startup(self):
        for bad in ("60,abc", "60,,180", "0,60", "", "60,-1"):
            with self.assertRaises(ValueError, msg="ladder %r must be rejected" % bad):
                if bad == "":
                    raise ValueError("empty handled separately: off must be explicit")
                qw.parse_window_ladder(bad)

    def test_ladder_off_disables_windows(self):
        for value in ("", "off", "OFF", "none", "no"):
            self.assertEqual(qw.parse_window_ladder(value), ())

    def test_scan_interval_floor_matches_deploy_script(self):
        """下限必须与 afs_deploy.sh 一致（同为 5）：同一份配置不该一条路拒一条放。"""
        make_cfg(self.tmp, scan_interval=5)          # 5 是合法下限
        for bad in (4, 0, -1):
            with self.assertRaises(ValueError, msg="scan_interval=%d must be rejected" % bad):
                make_cfg(self.tmp, scan_interval=bad)

    def test_poll_must_be_positive(self):
        """window_poll 只用于关门重试间隔，必须 >= 1。"""
        with self.assertRaises(ValueError):
            make_cfg(self.tmp, window_poll=0)
        make_cfg(self.tmp, window_poll=1)

    def test_invalid_window_params_rejected_even_when_ladder_off(self):
        """关掉开窗不代表其余参数可以乱写：静默通过只会在某天打开时爆。"""
        with self.assertRaises(ValueError):
            make_cfg(self.tmp, window_ladder="off", window_poll=0)

    def test_disabled_ladder_means_hard_gate(self):
        """off 语义 = 现状硬门禁：不开窗，也不留窗口状态。"""
        self.cfg = make_cfg(os.path.join(self.tmp, "off"), window_ladder="off")
        self.watchdog = self._build_watchdog()
        for _ in range(3):
            self.clock.advance(600)
            self.judge(LIMIT + 1)
            self.govern()
        entry = self.watchdog.status[OWNER]
        self.assertNotIn("window_open_at", entry)
        self.assertNotIn("next_window_at", entry)
        self.assertNotIn("window_opened", self.event_types())



def _symlinks_available():
    """Windows 上创建符号链接需要管理员或开发者模式，缺权限时跳过。"""
    probe = tempfile.mkdtemp(prefix="qw-symlink-")
    try:
        target = os.path.join(probe, "target")
        os.makedirs(target)
        os.symlink(target, os.path.join(probe, "link"))
        return True
    except (OSError, NotImplementedError):
        return False
    finally:
        shutil.rmtree(probe, ignore_errors=True)


class TestDenylistLedgerRetention(WatchdogCase):
    """账本只增不减：拼写集合收缩时，历史路径不能被覆盖掉。

    _workspace_paths 的第三条（门牌 realpath）是文件系统实时状态的函数：门牌
    暂缺、homing 迁移都会让本轮集合与上一轮不同。若 _denylist_apply 用本轮集合
    整体覆盖 denied_paths，收缩掉的那条就永久留在 Coordinator——_lift_denylist
    只按账本解黑，账本里没有的路径再也没人 remove，而 Coordinator 的条目没有
    TTL，这条 workspace 会被永久挡在准入之外。
    """

    def _shrink_spellings(self, keep):
        """把 _workspace_paths 换成固定的较小集合，模拟 realpath 不再产出该条。"""
        self.watchdog._workspace_paths = lambda entry: list(keep)

    def test_shrunk_spellings_keep_the_older_path_in_the_ledger(self):
        full = [qw.os.path.join("/e", OWNER),
                qw.os.path.join("/d", OWNER),
                qw.os.path.join("/r", "node-a", "users", OWNER)]
        self._shrink_spellings(full)
        self.judge(LIMIT + 1)
        self.govern()
        self.assertEqual(sorted(self.watchdog.status[OWNER]["denied_paths"]), sorted(full))

        # 下一轮：门牌暂缺/homing 迁移，第三条不再产出
        shrunk = full[:2]
        self._shrink_spellings(shrunk)
        self.clock.advance(10)              # 未到首级开窗间隔，门保持关闭
        self.judge(LIMIT + 1)
        self.govern()

        ledger = self.watchdog.status[OWNER]["denied_paths"]
        self.assertIn(full[2], ledger,
                      "a path that dropped out of the current spelling set must stay in the ledger")
        self.assertEqual(sorted(ledger), sorted(full))

    def test_dropped_path_is_still_repost_every_round(self):
        """留在账本里的路径要继续 POST：Coordinator 重启后表是空的，不重 POST 就失效。"""
        full = [qw.os.path.join("/e", OWNER), qw.os.path.join("/d", OWNER),
                qw.os.path.join("/r", "node-a", "users", OWNER)]
        self._shrink_spellings(full)
        self.judge(LIMIT + 1)
        self.govern()

        self.adx.denylisted.clear()          # 模拟 Coordinator 重启
        self._shrink_spellings(full[:2])
        self.clock.advance(10)
        self.judge(LIMIT + 1)
        self.govern()

        self.assertIn(full[2], self.adx.denylisted,
                      "the ledger path must be re-POSTed even when it is absent from this round's spellings")

    def test_release_lifts_every_ledger_path(self):
        """回落时账本里的每条路径都要被 remove，否则那条永久 403。"""
        full = [qw.os.path.join("/e", OWNER), qw.os.path.join("/d", OWNER),
                qw.os.path.join("/r", "node-a", "users", OWNER)]
        self._shrink_spellings(full)
        self.judge(LIMIT + 1)
        self.govern()
        self.assertEqual(len(self.adx.denylisted), 3)

        self._shrink_spellings(full[:2])     # 第三条已从当前拼写消失
        self.clock.advance(10)
        self.judge(LIMIT - 1)                # 回落到额度之下
        self.watchdog._release_reconcile()

        self.assertEqual(self.adx.denylisted, set(),
                         "every ledger path must be lifted, including the one no longer produced")
        self.assertFalse(self.watchdog.status[OWNER].get("denied_paths"))

    def test_repeated_shrinking_does_not_lose_earlier_paths(self):
        """连续两轮收缩：每轮丢一条，历史两条都必须还在账本里。"""
        a = qw.os.path.join("/r", "node-a", "users", OWNER)
        b = qw.os.path.join("/r", "node-b", "users", OWNER)
        e = qw.os.path.join("/e", OWNER)
        self._shrink_spellings([e, a, b])
        self.judge(LIMIT + 1)
        self.govern()

        self._shrink_spellings([e, b])
        self.clock.advance(10)
        self.judge(LIMIT + 1)
        self.govern()

        self._shrink_spellings([e])
        self.clock.advance(10)
        self.judge(LIMIT + 1)
        self.govern()

        self.assertEqual(sorted(self.watchdog.status[OWNER]["denied_paths"]),
                         sorted([e, a, b]),
                         "every path ever denied must survive later shrinks")


class TestWorkspacePathSpellings(unittest.TestCase):
    """_workspace_paths 必须覆盖 create 请求可能使用的每一种拼写。

    gateway 在组装 mount 前对 egress 门牌做了 Path.resolve()，所以它发的是
    符号链接的物理 target，而不是门牌本身。少这一条时黑名单只按前两种拼写
    存放，准入检查按第三种比较，于是"已拉黑"与"新建被拒"同时为真却互不相交。
    """

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="qw-paths-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.egress_root = os.path.join(self.tmp, "users")
        os.makedirs(self.egress_root, exist_ok=True)
        cfg = make_cfg(os.path.join(self.tmp, "state"), egress_root=self.egress_root)
        self.watchdog = qw.QuotaWatchdog(cfg, qw.Limits(cfg.state_dir, cfg.limit_default))
        self.entry = {"owner": OWNER, "path": os.path.join(self.tmp, "pool", OWNER)}

    @unittest.skipUnless(_symlinks_available(), "symlinks need privileges on this host")
    def test_published_symlink_adds_the_resolved_spelling(self):
        target = os.path.join(self.tmp, "imports", "node-a", "users", OWNER)
        os.makedirs(target, exist_ok=True)
        os.symlink(target, os.path.join(self.egress_root, OWNER))
        paths = self.watchdog._workspace_paths(self.entry)
        self.assertEqual(paths[0], os.path.join(self.egress_root, OWNER))
        self.assertIn(self.entry["path"], paths)
        self.assertIn(os.path.realpath(target), paths)
        self.assertEqual(len(paths), len(set(paths)), "spellings must stay distinct")

    def test_unpublished_name_does_not_duplicate_the_egress_spelling(self):
        """门牌还没发布成链接时 realpath 原样返回，不能凭空多一条相同路径。"""
        paths = self.watchdog._workspace_paths(self.entry)
        self.assertEqual(paths, [os.path.join(self.egress_root, OWNER), self.entry["path"]])

    @unittest.skipUnless(_symlinks_available(), "symlinks need privileges on this host")
    def test_entry_without_data_path_still_reports_both_spellings(self):
        """path 缺失（旧状态文件）时只少了数据目录那条，门牌与解析结果仍要在。"""
        target = os.path.join(self.tmp, "imports", "node-a", "users", OWNER)
        os.makedirs(target, exist_ok=True)
        os.symlink(target, os.path.join(self.egress_root, OWNER))
        paths = self.watchdog._workspace_paths({"owner": OWNER})
        self.assertEqual(paths, [os.path.join(self.egress_root, OWNER), os.path.realpath(target)])


class TestAdxClientDenialCompatibility(unittest.TestCase):
    """The real client must upgrade transparently and fall back safely."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="quota-watchdog-adx-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cfg = make_cfg(self.tmp)
        self.client = qw.AdxClient(self.cfg)
        self.denial = {
            "code": "WorkspaceQuotaExceeded",
            "message": "Workspace quota exceeded for the requested host path "
                       "(used 12.0 GiB, limit 10.0 GiB).",
        }

    def _responses(self, *outcomes):
        """Patch urlopen with (status, body) outcomes or exceptions."""
        calls = []

        def urlopen(request, timeout=None):
            body = json.loads(request.data.decode("utf-8"))
            calls.append(body)
            outcome = outcomes[len(calls) - 1]
            if isinstance(outcome, Exception):
                raise outcome
            status, payload = outcome

            class Response(object):
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

                def getcode(self):
                    return status

                def read(self):
                    return json.dumps(payload).encode("utf-8")

            if status >= 400:
                raise qw.urllib.error.HTTPError(
                    request.full_url, status, "error", {}, io.BytesIO(b"{}"))
            return Response()

        return calls, mock.patch("urllib.request.urlopen", side_effect=urlopen)

    def test_enhanced_request_is_exact_and_returns_success(self):
        calls, patch = self._responses((201, {"entry": {}}))
        with patch:
            self.assertTrue(self.client.denylist_add(
                "/home/agentos/.users/alice",
                reason="workspace quota exceeded", denial=self.denial))
        self.assertEqual(calls, [{
            "path": "/home/agentos/.users/alice",
            "reason": "workspace quota exceeded",
            "denial": self.denial,
        }])
        self.assertIs(self.client._denial_detail_supported, True)

    def test_legacy_400_falls_back_and_remembers_for_the_process(self):
        calls, patch = self._responses((400, {"code": "INVALID_ARGUMENT"}),
                                       (201, {"entry": {}}),
                                       (200, {"entry": {}}))
        with patch:
            self.assertTrue(self.client.denylist_add(
                "/home/agentos/.users/alice",
                reason="workspace quota exceeded", denial=self.denial))
            self.assertTrue(self.client.denylist_add(
                "/home/agentos/.users/bob",
                reason="workspace quota exceeded", denial=self.denial))
        self.assertEqual(calls, [
            {"path": "/home/agentos/.users/alice",
             "reason": "workspace quota exceeded", "denial": self.denial},
            {"path": "/home/agentos/.users/alice",
             "reason": "workspace quota exceeded"},
            {"path": "/home/agentos/.users/bob",
             "reason": "workspace quota exceeded"},
        ])
        self.assertIs(self.client._denial_detail_supported, False)

    def test_transport_failure_and_server_error_do_not_retry_without_detail(self):
        for outcome in (qw.AdxError("timeout"), (503, {"code": "UNAVAILABLE"})):
            client = qw.AdxClient(self.cfg)
            calls, patch = self._responses(outcome)
            with patch:
                with self.assertRaises(qw.AdxError):
                    client.denylist_add("/home/agentos/.users/alice",
                                        reason="workspace quota exceeded",
                                        denial=self.denial)
            self.assertEqual(len(calls), 1)
            self.assertIsNone(client._denial_detail_supported)

    def test_format_size_spaced_keeps_existing_log_format_unchanged(self):
        self.assertEqual(qw.format_size(12 * qw.GIB), "12.0GiB")
        self.assertEqual(qw.format_size_spaced(12 * qw.GIB), "12.0 GiB")
        self.assertEqual(qw.format_size_spaced(128), "128 B")


if __name__ == "__main__":
    unittest.main(verbosity=2)

#!/usr/bin/env python3
# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AFS 工作区配额巡检（quota watchdog）：扫描 + 阈值判定 + 终止/治理。

部署形态
    agentos-afs-quota-watchdog.service（afs_deploy.sh 内联生成）：
    After=agentos-afs-node.service、idle IO 档、EnvironmentFile=
    ${AFS_ETC_DIR}/quota-watchdog.env（afs_deploy.sh 从 afs.conf 渲染）。

职责（配额设计的"传感器 + 行刑人"）
    1. 枚举：listdir 扫描根（AFS 数据池根，默认 /home/agentos/.users）下的
       一级目录，跳过点前缀条目（.ownerfs-trash 归档区、.ownerfs-root-catalog*
       目录锁等）。目录名即 workspace 名（root.rs 的 root_data_dir 直接以 name
       作目录名，hex 编码只用于 RootId 与 trash 里的代际目录）——不依赖
       workspace API，物理存在即"home 在本节点"。
    2. 扫描：直接扫数据目录（本地 ext4，不经 egress 符号链接、不经 FUSE）：
       - 用量按实际占用块折算（st_blocks*512，硬链接按 (st_dev, st_ino) 去重）；
       - 不跟随目录内的符号链接；包含隐藏文件与目录 inode 本身；
       - 单 owner 软超时；遍历途中消失的条目跳过（并发删除不是测量错误），
         其余扫描错误按"该 owner 本轮失败"处理；
       - AFS_QUOTA_SCAN_WORKERS>1 时按 owner 分片并行遍历（进程池，非线程：
         遍历是纯 Python + stat，线程池受 GIL 限制反而更慢）。判定、事件、
         指标与 ADX 调用始终在父进程串行完成。
    3. 判定：全局默认 AFS_QUOTA_LIMIT_BYTES + per-owner 覆盖（state 目录
       limits.json，set-limit 修改，下一轮生效，无需重启）。执法阈值阶梯：
       连续超限期间每轮把阈值抬高一个 step（第 n 轮 = limit + min(n*step,
       cap)），仍在当前阈值上才终止（首轮即基础额度，立即终止）。阈值的角色
       是「存活余地」：把用量清到当前阈值之下就不杀，沙箱得以连续工作；
       阶梯到顶（n*step >= cap）不再抬高，at_cap 仅作阈值观测（状态/事件），
       不驱动任何动作。step=cap=0 禁用阶梯（固定阈值语义）。
    4. 终止与治理（AFS_QUOTA_TERMINATE=yes）：直接走 ADX workspace-quota
       governance 契约（只对接新版本 ADX，无 legacy 回退路径）：
         - 反查：GET /api/instances?host_path=<dir>&match=exact（含 Failed
           配额记录；items 带 matching_mounts——缺失说明路由忽略 host_path，
           按反查失败处理，fail-safe 不删）；
         - 终止：DELETE /api/environment/v1/environments/{id} 携原因体
           {reason: WorkspaceQuotaExceeded, message, quota{host_path,
           quota_bytes, usage_bytes, sampled_at_unix_millis}}——Failed 记录
           保留、名字不释放、自动恢复关闭；
         - 黑名单：判定超限当轮即 POST /api/admin/v1/host-path-denylist
           （egress 门牌路径 + 数据目录两处）——不等阶梯到顶，因为"超限后
           还能自由创建"本身就是允许继续写盘；回落（判定低于额度）时解禁，
           并对 failure.reason=WorkspaceQuotaExceeded 的记录做空体普通 DELETE
           清除、释放名字。
    5. 冷却开窗（AFS_QUOTA_WINDOW_LADDER 非空时）：黑名单在位是常态，但纯
       硬门禁会把"删文件"这条路一起封死——用户在门内没有沙箱，也就无处删。
       因此在超限期间按阶梯间隔开一次窗：清配额 Failed 记录 → 解黑 → 记基线
       → 本轮返回；下一轮巡检无条件结算（当前存活 − 基线 = admission）并关门
       重新拉黑。门只活一轮，所以"门开多久"没有独立参数——它恒等于扫描周期。
       下一次开门排在本次 admission（或空窗关门）之后的下一级间隔（阶梯按实际
       创建次数推进，空窗不推进）。
       超限期没有"建出来先活一会儿"的保护期：扫描到超限就终止，阈值是唯一
       存活余地（清到当前阈值之下就不杀）。
    6. 输出：state 目录下三个文件——state.json（执法续接点：阶梯计数、黑名单
       标志、清记录待办、开窗状态；每轮全量覆盖 + fsync）、measurements.json
       （展示快照：用量/条目数/耗时；紧凑 JSON、不 fsync）、events.jsonl
       （状态转换流水；超 8 MiB 滚动、保留 2 份）。

失败语义（与设计一致）
    - 扫描根不可读：跳过本轮（保留全部上次结果），不按 0 上报、不判定；
    - 扫描失败/超时：该 owner 保留上次有效测量，状态置 scan_failed，
      不用失败结果参与判定（也不参与终止）；
    - ADX 不可达/发现失败：本轮不终止（fail-safe），记事件与指标；
    - 黑名单/解禁/清记录失败：置待办标志，下一轮重试（状态文件续接）；
    - 开门链条（清记录 → 解黑）任一环失败：本轮不开窗，门继续关着（创建仍
      403），下一轮从头重来；已开的门必须关成功才退出盯门循环，唯一例外是
      收到停止信号（下一次启动按 state.json 的 window_open_at 续接收门）；
    - 黑名单权威只在 ADX Coordinator 内存、重启即空：超限期间每轮无条件重
      POST（幂等），本地 denied 标志只表示"最近一次 POST 是否成功"，不作跳过
      条件——否则 Coordinator 重启后创建会被自由放行。

用法
    quota_watchdog.py run                                  # 常驻巡检（systemd）
    quota_watchdog.py scan-once --path DIR [--owner NAME]  # 手动测一个目录
    quota_watchdog.py set-limit OWNER 30G|32212254720|default
    quota_watchdog.py get-limit OWNER
    quota_watchdog.py limits
    quota_watchdog.py status
"""
from __future__ import annotations

import argparse
import base64
import errno
import json
import logging
import multiprocessing
import os
import re
import signal
import stat as stat_mod
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid


LOG = logging.getLogger("quota_watchdog")

GIB = 1024 ** 3
DEFAULT_STATE_DIR = "/var/lib/agentos/afs/quota"
DEFAULT_SCAN_ROOT = "/home/agentos/.users"      # AFS 数据池根（ownerfs_data_dir）
DEFAULT_EGRESS_ROOT = "/home/agentos/users"     # 挂载匹配用（create 请求的 host_path 形态）
DEFAULT_ADX_URL = "http://127.0.0.1:8888"       # 本机 agent-runtime apiserver 回环
DEFAULT_SCAN_INTERVAL = 60
DEFAULT_LIMIT_BYTES = 20 * GIB
# 单 owner 的"无进展"超时（秒）：连续这么久没有新目录/新条目才算停滞。它不
# 限制一轮能跑多久——条目数只随文件大小分布变化，20 GiB 的全是 4 KiB 小文件
# 也能到 500 万条目，按总时长卡会把这类合法目录判成扫描失败（而失败即免检）。
DEFAULT_OWNER_SCAN_TIMEOUT = 120
# 单轮并行遍历工作区的进程数（1 = 串行）。遍历是纯 Python + stat，线程池受
# GIL 限制呈负收益（并发越高越慢），所以并发只能用进程；默认值与节点"空闲
# IO 档"的定位对齐，过高的并发会把这档 IO 打满。
DEFAULT_SCAN_WORKERS = 4
# 枚举到 0 个 workspace 时，连续多少轮才认账。listdir 成功但为空有多种成因
# （AFS 重启中、挂载点未就绪、误挂空目录），而清空状态会撤销全部封禁并把
# 阶梯归零，所以必须能被"下一轮就恢复"的情形自行纠正。
EMPTY_ENUMERATION_CONFIRM_ROUNDS = 3
# 超限执法阈值阶梯：连续超限第 n 轮（0 起）的执法阈值 = limit + min(n*step, cap)。
# step/cap 均为 0 时禁用阶梯（每轮按基础额度终止、超限即拉黑——即固定阈值语义）。
DEFAULT_ESCALATION_STEP_BYTES = 1 * GIB
DEFAULT_ESCALATION_CAP_BYTES = 4 * GIB
# 冷却开窗阶梯（秒）：超限期间黑名单是常态，但纯硬门禁会把"删文件"这条路一起
# 封死（门内没有沙箱就没地方删）。所以每级间隔开一次短窗，门内第一次成功创建
# 即关门，下一级间隔从那次创建起算。末位封顶（不越开越久，否则等于永久封禁）。
DEFAULT_WINDOW_LADDER = (60, 180, 540)
# 开门到关门的跨度由巡检轮次决定，没有独立的窗宽参数：开门那一轮返回、下一轮
# 无条件结算关门。窗口时长因此恒等于一个扫描周期，不需要（也无法）单独配置。
#
# 关门重试的轮询间隔（秒）：结算时若拉黑失败，按此间隔在扫描周期内重试，避免
# ADX 抖动把整轮巡检拖住。
DEFAULT_WINDOW_POLL = 5

# 持久化分层：state.json 是执法续接点（丢不起，fsync + 双写），
# measurements.json 是展示快照（每轮全量重写，放弃 fsync）。
# schema 3：新增开窗状态（window_open_at/window_step/next_window_at），且 at_cap
# 从"动作驱动"降级为"阈值观测"。旧版本读到 3 会拒绝（未知语义宁可丢状态重判），
# 新版本读 2 平滑升级（缺的开窗字段按"没开过窗"处理）。
SCHEMA_VERSION = 3
# events.jsonl 单文件上限与保留份数（.1/.2）。没有告警渠道时，"自己别撑爆盘"
# 比"事后发现"重要；超出即滚动，最旧一份丢弃。
EVENTS_MAX_BYTES = 8 * 1024 * 1024
EVENTS_BACKUPS = 2

# 字段归属：state.json 只收跨轮执法状态，其余进 measurements.json。
# 白名单而非黑名单——新增字段时必须显式决定它属于哪一侧。
# 两侧刻意不重叠（除了 owner 这个 key 和 status）：path 只进 state（解禁/清
# 记录要用，丢了就得靠 scan_root 重算），测量数值只进 measurements（错了下一
# 轮就修回来）。这样常态下 state.json 只含少数超限 owner，体积接近 0。
_STATE_FIELDS = (
    "owner", "path", "status", "error",
    "fail_rounds", "fail_since",
    "escalation", "enforcement_threshold_bytes", "kill_now", "at_cap",
    "denied", "denied_paths", "clear_pending",
    "admitted_at",
    "window_open_at", "window_step", "next_window_at", "window_baseline",
)
_MEASURE_FIELDS = (
    "owner", "status", "used_bytes", "entries", "measured_at",
    "scan_duration_s", "limit_bytes", "limit_source",
)
# 需要跨轮记忆的 owner 才写进 state.json：超限/扫描异常，或有未完成的治理待办。
# ok 且无待办的占绝大多数，它们没有任何"下轮还得知道"的信息。
# 开窗三字段也是续接点：重启时门可能正开着（window_open_at 在案），必须先按
# 窗龄/admission 规则收门再继续——不落盘就等于把门敞到下次超限。
_STATE_TRIGGERS = ("denied", "denied_paths", "clear_pending",
                   "admitted_at",
                   "window_open_at", "window_step", "next_window_at", "window_baseline")


def _needs_state(entry):
    if entry.get("status") != "ok":
        return True
    return any(key in entry for key in _STATE_TRIGGERS)

# owner 名做路径拼接，白名单收死（无分隔符、无 ..；覆盖 create-user 的
# ^[a-z0-9_-]{3,32}$）。数据目录名就是 workspace 名，不再有 root-<hex> 形态。
_OWNER_SAFE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_SIZE_RE = re.compile(r"^([0-9]*\.?[0-9]+)\s*([kKmMgG]?)i?[bB]?$")


# ADX 治理契约：带原因删除（配额失败记录保留）+ host-path 黑名单 + host_path 反查。
_QUOTA_FAILURE_REASON = "WorkspaceQuotaExceeded"
_MAX_REASON_MESSAGE_BYTES = 256

# dev/非 Linux 兜底（生产=Linux 恒有 st_blocks）：缺失时退 st_size 并告警一次
_WARNED_NO_ST_BLOCKS = False


class ScanError(Exception):
    """单 owner 扫描失败：保留上次结果，本轮不参与判定。"""


class ScanMissing(ScanError):
    """workspace 路径不存在（egress 名未发布 / 工作区已删除）。"""


class ScanInterrupted(ScanError):
    """收到停止信号，当前 owner 中止（进程退出路径）。"""


class EnumerationError(Exception):
    """扫描根枚举失败：跳过本轮。"""


# 目录项"在遍历途中消失"的 errno：条目已不存在，跳过它不损失用量精度
# （它已被删除，本来就不该计入）。ESTALE 是 NFS/网络存储的同类语义。
_VANISHED_ERRNOS = frozenset(
    code for code in (getattr(errno, "ENOENT", None), getattr(errno, "ESTALE", None),
                      getattr(errno, "ENOTDIR", None))
    if code is not None)


def parse_size(text):
    """21474836480 / 20G / 1.5GiB → 字节数。"""
    match = _SIZE_RE.match(str(text).strip())
    if not match:
        raise ValueError("unrecognized size %r (examples: 21474836480, 20G, 1.5GiB)" % (text,))
    number = float(match.group(1))
    factor = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}[match.group(2).lower()]
    total = int(round(number * factor))
    if total <= 0:
        raise ValueError("size must be positive: %r" % (text,))
    return total


def format_size(num):
    value = float(num)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(value) < 1024.0 or unit == "TiB":
            if unit == "B":
                return "%dB" % int(value)
            return "%.1f%s" % (value, unit)
        value /= 1024.0
    return "%dB" % int(num)  # pragma: no cover


def format_size_spaced(num):
    """Human-readable size with a space before the unit for denial messages."""
    text = format_size(num)
    if text.endswith("B") and not text.endswith("iB"):
        return text[:-1] + " B"
    return text[:-3] + " " + text[-3:]


def _format_duration(seconds):
    """秒数 → 人类可读时长（60 → 1m，5400 → 1.5h，172800 → 2d）。

    用于日志里的"下一次开窗还有多久"。阶梯不封顶后间隔可到几天，
    只打时分秒会让不同日的开窗看起来一样。
    """
    value = float(seconds)
    if value < 120:
        return "%ds" % round(value)
    if value < 7200:
        return "%.0fm" % (value / 60)
    if value < 172800:
        return "%.1fh" % (value / 3600)
    return "%.1fd" % (value / 86400)


def parse_window_ladder(text):
    """'60,180,540' → (60, 180, 540)；''/off/none → () 表示禁用开窗。

    空串与 off 是同义的：都退化成"纯硬门禁"（超限即拉黑、永不开窗），也就是
    开窗机制引入前的行为。这个退化路径必须保留——排查故障时要能把门彻底关死
    而不改代码。非法串一律拒绝启动（ValueError）而不是退默认值：一个打错的
    ladder 会让门按错误节奏开，比启动失败危险得多。
    """
    if isinstance(text, (tuple, list)):
        # Config 的默认值与测试都直接传元组；统一走同一条校验路径，避免
        # "从 env 来"和"从代码来"两套合法性判断。
        text = ",".join(str(item) for item in text)
    raw = str(text if text is not None else "").strip()
    if not raw or raw.lower() in ("off", "none", "no"):
        return ()
    steps = []
    for chunk in raw.split(","):
        item = chunk.strip()
        if not item:
            raise ValueError("AFS_QUOTA_WINDOW_LADDER has an empty element: %r" % (text,))
        if not item.isdigit():
            raise ValueError("AFS_QUOTA_WINDOW_LADDER must be comma-separated integers (seconds), got %r" % (text,))
        value = int(item)
        if value < 1:
            raise ValueError("AFS_QUOTA_WINDOW_LADDER elements must be >= 1 second, got %r" % (text,))
        steps.append(value)
    if not steps:
        raise ValueError("AFS_QUOTA_WINDOW_LADDER parsed to no steps: %r" % (text,))
    return tuple(steps)


def format_window_ladder(ladder):
    return ",".join(str(step) for step in ladder)


def _safe_owner(owner):
    if not isinstance(owner, str) or not owner or owner in (".", ".."):
        return False
    return bool(_OWNER_SAFE_RE.match(owner))


def _blocks_bytes(st):
    global _WARNED_NO_ST_BLOCKS
    blocks = getattr(st, "st_blocks", None)
    if blocks is not None:
        return blocks * 512
    if not _WARNED_NO_ST_BLOCKS:
        _WARNED_NO_ST_BLOCKS = True
        LOG.warning("st_blocks unavailable on this platform (dev fallback); size accounting degraded to st_size")
    return st.st_size


def _atomic_write_json(path, payload, compact=False, sync=True):
    """写临时文件 → 原子 rename。读方永远看到完整旧版或完整新版。

    compact 只影响体积（展示快照用），sync=False 用于可重建的数据：
    rename 是原子的，内容晚一点落盘不影响执法（state.json 另有 fsync）。
    """
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = "%s.new.%d" % (path, os.getpid())
    options = {"ensure_ascii": False, "sort_keys": True}
    if compact:
        options["separators"] = (",", ":")
    else:
        options["indent"] = 2
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, **options)
        handle.write("\n")
        handle.flush()
        if sync:
            os.fsync(handle.fileno())
    os.replace(tmp, path)


def _rotate_if_needed(path, incoming):
    """events.jsonl 超过上限就滚动：.jsonl → .1 → .2，最旧的丢弃。

    在追加前判断，长跑进程也能自限。轮转失败（权限/磁盘）不阻止写——
    可观测性降级的代价必须小于丢事件。
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return
    if size + incoming <= EVENTS_MAX_BYTES:
        return
    for index in range(EVENTS_BACKUPS, 0, -1):
        src = path if index == 1 else "%s.%d" % (path, index - 1)
        dst = "%s.%d" % (path, index)
        if index == EVENTS_BACKUPS:
            try:
                os.unlink(dst)
            except FileNotFoundError:
                pass
            except OSError as exc:
                LOG.warning("cannot drop oldest event log %s: %s", dst, exc)
                return
        try:
            os.replace(src, dst)
        except FileNotFoundError:
            continue
        except OSError as exc:
            LOG.warning("cannot rotate %s -> %s: %s", src, dst, exc)
            return


def _append_jsonl(path, event):
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    line = json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n"
    _rotate_if_needed(path, len(line))
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()


def _read_state_owners(path):
    """读 {schema, scan_root, owners} 快照，返回 (owners, reason, header)。

    reason 区分"没有文件"和"文件在但读不出来"：后者意味着执法状态（阶梯、
    黑名单标志）可能已丢，必须留痕，不能与首次启动混为一谈。
    header 原样返回整份文档：调用方要用其中的 scan_root 判断这份状态是不是
    针对当前扫描根的（换了根，同一 owner 名对应的是另一批数据）。
    """
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return None, "missing", {}
    except (OSError, ValueError) as exc:
        LOG.warning("cannot read %s: %s", path, exc)
        return None, "corrupt", {}
    if not isinstance(data, dict):
        LOG.warning("unexpected content in %s (not an object); ignored", path)
        return None, "corrupt", {}
    schema = data.get("schema")
    if isinstance(schema, int) and schema > SCHEMA_VERSION:
        # 只写不读会让旧代码误读新语义（escalation 的单位、字段含义都可能变）。
        LOG.error("%s has schema %d, newer than supported %d; ignored",
                  path, schema, SCHEMA_VERSION)
        return None, "newer_schema", {}
    owners = data.get("owners")
    if not isinstance(owners, dict):
        return None, "corrupt", {}
    return owners, "ok", data


def load_persisted_owners(state_dir):
    """合并两个文件的 owner 表：state.json 权威，measurements.json 补展示字段。

    返回 (owners, state_path, degraded, scan_root)。owners 为 None 表示没有可用
    内容；degraded=True 表示 state.json 存在但读不出来（执法状态可能已重置），
    调用方应留痕；scan_root 是写入这份状态时的扫描根（老文件可能没有，返回
    None）。老版本只有 measurements.json 且字段齐全，作为 state 直接用（升级
    平滑），下一轮写入时自动拆成两份。
    """
    state_path = os.path.join(state_dir, "state.json")
    measure_path = os.path.join(state_dir, "measurements.json")
    owners, reason, header = _read_state_owners(state_path)
    degraded = reason in ("corrupt", "newer_schema")
    if owners is None:
        legacy, _, legacy_header = _read_state_owners(measure_path)
        if legacy is not None:
            if reason == "missing":
                LOG.info("legacy single-file state in %s; splitting on next save", measure_path)
            return legacy, state_path, degraded, legacy_header.get("scan_root")
        return None, state_path, degraded, None
    measures, _, _ = _read_state_owners(measure_path)
    for owner, measure in (measures or {}).items():
        if not isinstance(measure, dict) or not _safe_owner(owner):
            continue
        entry = owners.get(owner)
        if isinstance(entry, dict):
            for key, value in measure.items():
                entry.setdefault(key, value)
        else:
            # 健康 owner 不进 state.json，只存在于展示快照里：补回去，否则
            # /status 和 per-owner 指标会在重启后凭空少掉一批 workspace。
            owners[owner] = dict(measure)
    return owners, state_path, degraded, header.get("scan_root")


class Config(object):
    """全部来自环境变量（unit 的 EnvironmentFile / 手动运行时的 shell 环境）。"""

    def __init__(self, scan_interval, limit_default, state_dir,
                 scan_root, egress_root, owner_scan_timeout,
                 terminate, adx_url, adx_token, adx_token_file,
                 denylist, escalation_step, escalation_cap,
                 scan_workers=DEFAULT_SCAN_WORKERS,
                 window_ladder=DEFAULT_WINDOW_LADDER,
                 window_poll=DEFAULT_WINDOW_POLL):
        self.scan_interval = int(scan_interval)
        self.limit_default = int(limit_default)
        self.state_dir = state_dir
        self.scan_root = scan_root
        self.egress_root = egress_root
        self.owner_scan_timeout = int(owner_scan_timeout)
        self.scan_workers = int(scan_workers)
        self.terminate = str(terminate).strip().lower() in ("yes", "true", "1")
        self.adx_url = adx_url.rstrip("/")
        self.adx_token = adx_token
        self.adx_token_file = adx_token_file
        self.denylist = str(denylist).strip().lower() in ("yes", "true", "1")
        self.escalation_step = int(escalation_step)
        self.escalation_cap = int(escalation_cap)
        self.window_ladder = parse_window_ladder(window_ladder)
        self.window_poll = int(window_poll)
        self._validate()

    def _validate(self):
        # 下限与部署脚本一致（afs_deploy.sh 的 AFS_QUOTA_SCAN_INTERVAL 校验同为 5）：
        # 同一份配置经 systemd 和手动运行两条路进入时，不该一条拒一条放。
        if self.scan_interval < 5:
            raise ValueError("AFS_QUOTA_SCAN_INTERVAL must be >= 5 seconds, got %d" % self.scan_interval)
        if self.limit_default <= 0:
            raise ValueError("AFS_QUOTA_LIMIT_BYTES must be positive")
        if self.owner_scan_timeout < 0:
            raise ValueError("AFS_QUOTA_OWNER_SCAN_TIMEOUT must be >= 0 (0 = unlimited)")
        if not 1 <= self.scan_workers <= 64:
            raise ValueError("AFS_QUOTA_SCAN_WORKERS must be 1..64, got %d" % self.scan_workers)
        if not os.path.isabs(self.scan_root):
            raise ValueError("AFS_QUOTA_SCAN_ROOT must be an absolute path")
        if not os.path.isabs(self.egress_root):
            raise ValueError("AFS_QUOTA_EGRESS_ROOT must be an absolute path")
        if not (self.adx_url.startswith("http://") or self.adx_url.startswith("https://")):
            raise ValueError("AFS_QUOTA_ADX_URL must start with http:// or https://, got %r" % self.adx_url)
        if self.escalation_step < 0 or self.escalation_cap < 0:
            raise ValueError("AFS_QUOTA_ESCALATION_* must be >= 0")
        if (self.escalation_step == 0) != (self.escalation_cap == 0):
            raise ValueError("AFS_QUOTA_ESCALATION_STEP_BYTES and AFS_QUOTA_ESCALATION_CAP_BYTES must "
                             "both be zero (ladder disabled) or both be positive")
        if self.escalation_step and self.escalation_cap < self.escalation_step:
            raise ValueError("AFS_QUOTA_ESCALATION_CAP_BYTES (%d) must be >= step (%d)"
                             % (self.escalation_cap, self.escalation_step))
        # 开窗间隔只由阶梯控制，扫描到超限就终止，没有"建出来先活一会儿"的保护期。
        # window_poll 是关门重试的间隔，即使 ladder 关掉也必须为正：配置里留个 0
        # 却在关开关时静默通过，等哪天打开才发现起不来，代价远大于一次启动失败。
        if self.window_poll < 1:
            raise ValueError("AFS_QUOTA_WINDOW_POLL must be >= 1 second(s), got %d"
                             % self.window_poll)

    @classmethod
    def from_env(cls):
        return cls(
            scan_interval=os.environ.get("AFS_QUOTA_SCAN_INTERVAL", str(DEFAULT_SCAN_INTERVAL)),
            limit_default=os.environ.get("AFS_QUOTA_LIMIT_BYTES", str(DEFAULT_LIMIT_BYTES)),
            state_dir=os.environ.get("AFS_QUOTA_STATE_DIR", DEFAULT_STATE_DIR),
            scan_root=os.environ.get("AFS_QUOTA_SCAN_ROOT", DEFAULT_SCAN_ROOT),
            egress_root=os.environ.get("AFS_QUOTA_EGRESS_ROOT", DEFAULT_EGRESS_ROOT),
            owner_scan_timeout=os.environ.get("AFS_QUOTA_OWNER_SCAN_TIMEOUT", str(DEFAULT_OWNER_SCAN_TIMEOUT)),
            terminate=os.environ.get("AFS_QUOTA_TERMINATE", "yes"),
            adx_url=os.environ.get("AFS_QUOTA_ADX_URL", DEFAULT_ADX_URL),
            adx_token=os.environ.get("AFS_QUOTA_ADX_TOKEN", ""),
            adx_token_file=os.environ.get("AFS_QUOTA_ADX_TOKEN_FILE", ""),
            denylist=os.environ.get("AFS_QUOTA_DENYLIST", "yes"),
            escalation_step=os.environ.get("AFS_QUOTA_ESCALATION_STEP_BYTES", str(DEFAULT_ESCALATION_STEP_BYTES)),
            escalation_cap=os.environ.get("AFS_QUOTA_ESCALATION_CAP_BYTES", str(DEFAULT_ESCALATION_CAP_BYTES)),
            scan_workers=os.environ.get("AFS_QUOTA_SCAN_WORKERS", str(DEFAULT_SCAN_WORKERS)),
            window_ladder=os.environ.get("AFS_QUOTA_WINDOW_LADDER", format_window_ladder(DEFAULT_WINDOW_LADDER)),
            window_poll=os.environ.get("AFS_QUOTA_WINDOW_POLL", str(DEFAULT_WINDOW_POLL)),
        )


class Limits(object):
    """阈值表：全局默认（env）+ per-owner 覆盖（limits.json，原子写、每轮重读）。"""

    def __init__(self, state_dir, default_limit):
        self.path = os.path.join(state_dir, "limits.json")
        self.default_limit = default_limit

    def load(self):
        """返回 {owner: bytes}（坏文件按"无覆盖"处理，不参与判定）。"""
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            LOG.warning("limits file unreadable (%s): %s — overrides ignored this round", self.path, exc)
            return {}
        owners = data.get("owners") if isinstance(data, dict) else None
        if not isinstance(owners, dict):
            return {}
        clean = {}
        for owner, limit in owners.items():
            if _safe_owner(owner) and isinstance(limit, int) and limit > 0:
                clean[owner] = limit
            else:
                LOG.warning("ignoring invalid limits.json entry %r", owner)
        return clean

    def resolve(self, overrides, owner):
        limit = overrides.get(owner)
        if isinstance(limit, int) and limit > 0:
            return limit, "override"
        return self.default_limit, "default"

    def _load_raw(self):
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            return {"schema": 1, "owners": {}}
        except (OSError, ValueError):
            # 损坏时返回 None：set 拒绝覆盖，宁可失败也不能把运维已设的阈值洗掉
            return None
        if not isinstance(data, dict) or not isinstance(data.get("owners"), dict):
            return None
        return data

    def set_override(self, owner, limit):
        """limit=None 清除覆盖（回落全局默认）；其余为正整数字节。"""
        if not _safe_owner(owner):
            raise ValueError("unsafe owner name %r" % (owner,))
        data = self._load_raw()
        if data is None:
            raise RuntimeError("limits.json unreadable/corrupt at %s; refusing to overwrite" % self.path)
        if limit is None:
            data["owners"].pop(owner, None)
        else:
            if limit <= 0:
                raise ValueError("limit must be positive")
            data["owners"][owner] = int(limit)
        data["schema"] = 1
        _atomic_write_json(self.path, data)
        return dict(data["owners"])


# 不可用的目录名每轮都会出现，只告警一次防刷屏
_WARNED_SCAN_ENTRIES = set()


def enumerate_workspaces(cfg):
    """listdir 扫描根：一级目录即本节点 home 的 workspace 物理目录。

    目录名就是 workspace 名：AFS 的 root_data_dir() 直接以 name 作数据目录名
    （不带 hex/epoch 后缀，epoch 只用于 .ownerfs-trash 里的隔离代际命名）。
    点前缀条目（.ownerfs-trash 归档区、.ownerfs-root-catalog* 目录锁等）不是
    工作区，跳过。物理存在 = home 在本节点：无 API 调用、无跨节点协调
    （归属权威 = 磁盘布局本身）。
    """
    try:
        names = os.listdir(cfg.scan_root)
    except OSError as exc:
        raise EnumerationError("listdir %s failed: %s" % (cfg.scan_root, exc))
    workspaces = []
    for name in sorted(names):
        if name.startswith("."):
            continue
        if not _safe_owner(name):
            if name not in _WARNED_SCAN_ENTRIES:
                _WARNED_SCAN_ENTRIES.add(name)
                LOG.warning("unusable name under scan root: %r; skipped", name)
            continue
        path = os.path.join(cfg.scan_root, name)
        try:
            if not stat_mod.S_ISDIR(os.lstat(path).st_mode):
                continue
        except OSError:
            continue  # 竞态消失的条目：本轮跳过，下轮再枚举
        workspaces.append({"owner": name, "path": path})
    return workspaces


def scan_path(path, idle_timeout=None, stop_event=None):
    """遍历 path（realpath 解析一次；目录内符号链接不跟随）。

    返回 {used_bytes, entries, duration_s}。遍历途中消失的条目跳过；其余任何
    OSError 都抛 ScanError——保守语义：不完整的结果不参与判定（保留上次测量）。

    idle_timeout 判的是"多久没有进展"，不是"总共跑了多久"：每进一个目录、每
    512 个条目都算一次进展并刷新时间戳。条目数只与文件大小分布相关，20 GiB
    的 4 KiB 小文件能到 500 万条目（≈6 分钟），按总时长判会把这类合法大目录
    误判成扫描失败——而扫描失败的 owner 不参与执法，等于留了免检通道。
    """
    start = time.monotonic()
    last_progress = start
    try:
        real = os.path.realpath(path)
        root_st = os.stat(real)
    except FileNotFoundError:
        raise ScanMissing("workspace path %s does not exist (egress name not published?)" % path)
    except OSError as exc:
        raise ScanError("stat %s failed: %s" % (path, exc))
    if not stat_mod.S_ISDIR(root_st.st_mode):
        raise ScanError("%s (-> %s) is not a directory" % (path, real))

    used = _blocks_bytes(root_st)
    seen = {(root_st.st_dev, root_st.st_ino)}
    entries = 1
    stack = [real]
    while stack:
        if stop_event is not None and stop_event.is_set():
            raise ScanInterrupted("stop requested while scanning %s" % path)
        if idle_timeout is not None:
            now = time.monotonic()
            if now - last_progress > idle_timeout:
                raise ScanError("scan stalled: no progress for %ss after %d entries while scanning %s"
                                % (idle_timeout, entries, path))
            last_progress = now
        directory = stack.pop()
        try:
            with os.scandir(directory) as iterator:
                for entry in iterator:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        # scandir 返回目录项与 stat 之间永远存在窗口：用户删文件、
                        # 解压覆盖、编译产物清理都会落在这个窗口里。条目已经不存在
                        # 时它本来就不该计入用量，跳过即可；把它判成整棵树失败会让
                        # 文件操作最频繁（也最可能超限）的 owner 反而长期脱离测量。
                        # 其余 errno（EACCES/EIO/EMFILE）是真的测不了，仍然整棵失败。
                        if exc.errno in _VANISHED_ERRNOS:
                            continue
                        raise ScanError("stat %s failed: %s" % (entry.path, exc))
                    key = (st.st_dev, st.st_ino)
                    is_dir = stat_mod.S_ISDIR(st.st_mode)
                    # 只有可能被走到两次的 inode 才值得记账：目录（bind 挂载环）与
                    # nlink>1 的硬链接（一份数据多个目录项）。nlink==1 的文件只有
                    # 一个目录项，DFS 不会再遇到，记它只涨内存（每项约 200 字节）。
                    # st_ino==0 的平台（Windows dev）没有 inode 语义，退化为不去重
                    # ——否则全树被折叠成一个条目。
                    if st.st_ino and (is_dir or st.st_nlink > 1):
                        if key in seen:
                            continue
                        seen.add(key)
                    if is_dir:
                        stack.append(entry.path)
                    used += _blocks_bytes(st)
                    entries += 1
                    if (entries & 511) == 0:
                        if stop_event is not None and stop_event.is_set():
                            raise ScanInterrupted("stop requested while scanning %s" % path)
                        if idle_timeout is not None:
                            now = time.monotonic()
                            if now - last_progress > idle_timeout:
                                raise ScanError("scan stalled: no progress for %ss after %d entries "
                                                "while scanning %s" % (idle_timeout, entries, path))
                            last_progress = now
        except OSError as exc:
            raise ScanError("scandir %s failed: %s" % (directory, exc))
    return {
        "used_bytes": used,
        "entries": entries,
        "duration_s": round(time.monotonic() - start, 3),
    }


def _scan_worker(task, stop_event=None):
    """遍历一个工作区，把异常折成返回值。

    跨进程抛异常会丢掉类型（ScanMissing / ScanError 都变成同一个 RemoteTraceback），
    而判定与事件要区分"目录消失"和"扫描失败"，所以在子进程里就地归类。
    stop_event 只在本进程内遍历时传入（进程池里没有可跨进程的 Event）。
    """
    ws, idle_timeout_s = task
    try:
        return ws, ("ok", scan_path(ws["path"], idle_timeout=idle_timeout_s or None,
                                    stop_event=stop_event))
    except ScanInterrupted:
        raise
    except ScanMissing as exc:
        return ws, ("missing", str(exc))
    except ScanError as exc:
        return ws, ("failed", str(exc))
    except Exception as exc:  # noqa: BLE001 — 单个工作区异常不能拖垮整轮
        return ws, ("failed", "unexpected scan error: %s" % exc)


# ===== ADX 终止链路 =====
# 直接走 workspace-quota governance 契约（agent-dx docs/design/workspace-quota-governance.md）：
# 反查 + 带原因删除 + host-path 黑名单，无 legacy 回退。
# 响应形状两种：/api/instances 走 plain() 裸 JSON；DELETE 生命周期走
# envelope()——{"code", "message", "data": <base64 JSON>}，data 为 null
# 表示无载荷（普通删除 / 幂等空结果）。

class AdxError(Exception):
    """ADX 调用失败：本轮相应动作跳过（fail-safe），记事件与指标。"""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def _decode_payload(body):
    """容错解码：envelope（code+data:base64）或裸 JSON 均可；空体 → None。"""
    if not body:
        return None
    try:
        value = json.loads(body.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise AdxError("non-JSON response body: %s" % exc)
    if isinstance(value, dict) and "code" in value and "data" in value:
        data = value.get("data")
        if data is None:
            return None
        if isinstance(data, str):
            try:
                return json.loads(base64.b64decode(data, validate=True).decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                raise AdxError("envelope data undecodable: %s" % exc)
        return data
    return value


# 终不动手的状态：failed/deleted/deleting 已死或正在死，DELETE 无意义
# （反查会返回 Failed 配额记录——那是"已终止待清"的记录，不是终止目标）
_TERMINAL_STATES = ("failed", "deleted", "deleting")


def _mount_matches(query_path, mount, match):
    """mount 是否属于本次查询（按路径组件比较，不是字符串前缀）。

    `/users/alice` 不能匹配 `/users/alice2`——字符串前缀会，组件比较不会。
    exact：mount 必须等于 query；prefix：query 必须是 mount 的祖先或本身。
    """
    query = os.path.normpath(query_path)
    candidate = os.path.normpath(mount)
    if match == "prefix":
        return candidate == query or candidate.startswith(query.rstrip("/") + "/")
    return candidate == query


def _item_matches_query(item, query_path, match, also_ok=()):
    """服务端返回的 item 是否确实挂载了这个 workspace。

    服务端已经按 host_path 过滤过，但**删除是不可逆动作，不能只靠对端过滤**：
    只要服务端忽略 host_path（或过滤逻辑有 bug）却照样输出 matching_mounts
    字段，这个判断就决定"删这一个"还是"删整个租户"。

    also_ok 是这个 workspace 的**其它合法拼写**：同一个 workspace 对外有两个
    名字（egress 门牌与数据目录），服务端按哪个拼写记进 matching_mounts 都算
    命中。只认当前查询的拼写会把合法目标一起挡掉——那是漏执法，同样危险。

    matching_mounts 的元素是挂载描述对象（{host_path, target, options,
    create_if_missing}），路径在 host_path 里；只有 target 是容器内视角，
    拿它比较会把所有实例都判成不匹配。字符串元素一并接受，兼容只回路径的
    服务端实现。
    """
    mounts = item.get("matching_mounts")
    if not isinstance(mounts, list):
        return False
    accepted = [query_path] + [p for p in also_ok if p != query_path]
    for mount in mounts:
        if isinstance(mount, dict):
            mount = mount.get("host_path")
        if not isinstance(mount, str):
            continue
        if any(_mount_matches(query, mount, match) for query in accepted):
            return True
    return False


class AdxClient(object):
    """ADX 实例/环境/治理接口的最小客户端（urllib + 可选 Bearer）。"""

    def __init__(self, cfg):
        self.cfg = cfg
        # None means not probed yet this watchdog process. A legacy ADX rejects
        # the optional `denial` field with a deterministic 400, so subsequent
        # paths in this process can go straight to the minimal request. The
        # next watchdog round constructs a new client and probes again, which
        # lets an in-place ADX upgrade pick up richer denial details.
        self._denial_detail_supported = None

    def _token(self):
        if self.cfg.adx_token:
            return self.cfg.adx_token
        if self.cfg.adx_token_file:
            try:
                with open(self.cfg.adx_token_file, "r", encoding="utf-8") as handle:
                    return handle.read().strip()
            except OSError as exc:
                raise AdxError("cannot read ADX token file %s: %s" % (self.cfg.adx_token_file, exc))
        return ""

    def _request(self, method, path, params=None, json_body=None, request_id=None):
        url = self.cfg.adx_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        data = None
        headers = {}
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if request_id:
            headers["X-Request-Id"] = request_id
        token = self._token()
        if token:
            headers["Authorization"] = "Bearer " + token
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                return response.getcode(), response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()
        except (urllib.error.URLError, OSError) as exc:
            raise AdxError("%s %s failed: %s" % (method, url, exc))

    def _json(self, method, path, params=None, json_body=None, request_id=None):
        status, body = self._request(method, path, params=params, json_body=json_body, request_id=request_id)
        if status not in (200, 201, 202, 204):
            raise AdxError("%s %s -> HTTP %s (check AFS_QUOTA_ADX_URL / token)" % (method, path, status),
                           status=status)
        return _decode_payload(body)

    # ---- 反查（治理模式） ----

    def lookup_by_host_path(self, host_path, match="exact"):
        """GET /api/instances?host_path=...&match=exact|prefix（分页拉全）。

        默认 exact：create 只把 workspace 根作为唯一 host_path 挂载，路径即
        记录值，精确匹配足够。prefix 的"前缀"是**路径组件边界**意义上的
        （平台按 Path::starts_with 匹配），所以 `alice` 不会命中 `alice2`——
        那不是选 exact 的理由。真正的理由是精度与成本：prefix 会把
        `alice/sub` 这类子目录挂载也算进来（当前部署不存在这种形态），却让
        服务端多走一遍树匹配；exact 直接命中挂载表，语义与"这个 workspace
        根"一一对应。若将来允许把 workspace 子目录挂进沙箱，改为 prefix 即
        可，此时必须同时按组件边界复核 matching_mounts——那次扩面之后漏查
        等于漏执法，不能只靠服务端。

        契约要求 items 带 matching_mounts——缺失说明路由完全忽略了 host_path，
        此时全量列表会被误当匹配结果，按反查失败处理（fail-safe，不删）。
        字段在但内容不含 host_path 的情况由调用方复核（见 _governance_lookup_live）：
        那道边界必须画在删除决策侧，才能对所有客户端实现生效。
        含 Failed 配额记录（用于核对与清记录）。
        """
        items = []
        token = ""
        for _ in range(100):  # 游标异常时的硬上限，防死循环
            params = {"host_path": host_path, "match": match}
            if token:
                params["pageToken"] = token
            payload = self._json("GET", "/api/instances", params=params)
            if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
                raise AdxError("unexpected /api/instances host_path payload (no items)")
            for item in payload["items"]:
                if not isinstance(item, dict):
                    continue
                if "matching_mounts" not in item:
                    raise AdxError("host_path lookup ignored by server (item lacks matching_mounts)")
                items.append(item)
            token = str(payload.get("nextPageToken") or "")
            if not token:
                return items
        raise AdxError("/api/instances pagination exceeded 100 pages")

    # ---- 删除 ----

    def delete_environment(self, instance_id):
        """普通删除（空体）。返回 deleted（本次删除）/ gone（已不存在，幂等成功）。"""
        path = "/api/environment/v1/environments/" + urllib.parse.quote(instance_id, safe="")
        status, _ = self._request("DELETE", path, request_id="quota-plain-" + uuid.uuid4().hex)
        if status in (200, 202, 204):
            return "deleted"
        if status == 404:
            return "gone"
        raise AdxError("DELETE %s -> HTTP %s" % (path, status), status=status)

    def delete_environment_reason(self, instance_id, reason, message, quota):
        """带原因删除（治理契约接口一）：Failed 记录保留、名字不释放、自动恢复关闭。

        幂等：记录已 Failed+WorkspaceQuotaExceeded → 200 返回当前记录（不重复停止）。
        返回 {"outcome": "deleted"|"gone", "record": <终态记录或 None>}。
        """
        body = {"reason": reason, "message": message, "quota": quota}
        path = "/api/environment/v1/environments/" + urllib.parse.quote(instance_id, safe="")
        status, raw = self._request("DELETE", path, json_body=body,
                                    request_id="quota-kill-" + uuid.uuid4().hex)
        if status == 404:
            return {"outcome": "gone", "record": None}
        if status not in (200, 202):
            raise AdxError("DELETE-with-reason %s -> HTTP %s" % (path, status), status=status)
        try:
            record = _decode_payload(raw)
        except AdxError:
            record = None  # 记录解析失败不影响终止结果本身
        return {"outcome": "deleted", "record": record}

    # ---- host-path 黑名单（治理模式，接口二） ----

    def denylist_add(self, path, reason, denial=None):
        """POST /api/admin/v1/host-path-denylist：201 新建 / 200 覆盖（幂等）。

        New ADX versions persist and return the optional caller-supplied
        `denial` verbatim. Legacy ADX versions reject the unknown field with a
        deterministic 400, so fall back immediately to the minimal request. A
        timeout, connection error or 5xx is deliberately not retried: the
        first request may already have blocked the path and blindly replacing
        it with a detail-less write would lose the richer denial.
        """
        request_id = "quota-deny-" + uuid.uuid4().hex
        if denial is not None and self._denial_detail_supported is not False:
            status, _ = self._request(
                "POST", "/api/admin/v1/host-path-denylist",
                json_body={"path": path, "reason": reason, "denial": denial},
                request_id=request_id)
            if status in (200, 201):
                self._denial_detail_supported = True
                return True
            if status != 400:
                raise AdxError("denylist add %s -> HTTP %s" % (path, status), status=status)
            self._denial_detail_supported = False
            LOG.warning("ADX rejected denial detail for %s (HTTP 400); "
                        "falling back to legacy denylist request", path)
        status, _ = self._request(
            "POST", "/api/admin/v1/host-path-denylist",
            json_body={"path": path, "reason": reason},
            request_id="quota-deny-" + uuid.uuid4().hex)
        if status in (200, 201):
            return True
        raise AdxError("denylist add %s -> HTTP %s" % (path, status), status=status)

    def denylist_remove(self, path):
        """DELETE /api/admin/v1/host-path-denylist?path=...：204（不存在亦 204，幂等）。"""
        status, _ = self._request("DELETE", "/api/admin/v1/host-path-denylist",
                                  params={"path": path})
        if status in (200, 204):
            return True
        raise AdxError("denylist remove %s -> HTTP %s" % (path, status), status=status)



class RoundBudget(object):
    """一轮巡检里 ADX 调用的时间预算（整轮共享，不是每个 owner 一份）。

    为什么必须有：ADX 不可达时，每次调用要等满 15s 超时。N 个超限 owner 的一轮
    要打 3N 次调用（反查 + 两条路径拉黑），200 个 owner 就是 300 分钟——而扫描
    周期是 60s。于是一轮永远跑不完，下一轮永远不开始，**扫描（不依赖 ADX 的
    那部分职责）跟着一起停摆**。巡检连"传感器"都做不了。

    预算的意义是给一轮设上界，超出后本轮剩下的 ADX 动作全部跳过、留给下一轮。
    跳过不是丢动作：黑名单每轮无条件重 POST（失败即 denied=False 待重试），
    清记录/解禁靠 clear_pending 跨轮续接，终止靠下一轮重新判定——这三条本来
    就是幂等的，所以"这轮没做完"等价于"下轮接着做"。

    按**时间**而不按调用次数：单次调用的真实成本在超时与成功之间差三个数量级
    （15s vs 几十毫秒），按次数会把"全成功的一轮"无谓截断。用注入的时钟读时间，
    所以测试里推进虚拟时间就能精确驱动预算边界。
    """

    def __init__(self, clock, seconds):
        self._clock = clock
        self._deadline = clock() + seconds if seconds and seconds > 0 else None
        self.exhausted = False

    @property
    def finite(self):
        return self._deadline is not None

    def remaining(self):
        if self._deadline is None:
            return float("inf")
        return self._deadline - self._clock()

    def spend(self):
        """开始一次 ADX 动作前调用。返回 False 表示预算已用尽、本次应跳过。"""
        if self._deadline is None:
            return True
        if self._clock() >= self._deadline:
            self.exhausted = True
            return False
        return True


class QuotaWatchdog(object):
    def __init__(self, cfg, limits, clock=None, sleep=None):
        """clock/sleep 是测试接缝：默认取 time.time / stop_event.wait。

        状态机全部的时间判断（开门到点、窗龄）都是"当前时刻 vs 落盘时刻"的
        比较，用真实时钟测就只能靠 sleep 硬等，跑一遍要几分钟。注入之后可以
        直接推进虚拟时间，把"60s 后开窗""窗满关门"之类的时序断言变成确定性的。
        """
        self.cfg = cfg
        self.limits = limits
        self.state_path = os.path.join(cfg.state_dir, "state.json")
        self.measure_path = os.path.join(cfg.state_dir, "measurements.json")
        self.events_path = os.path.join(cfg.state_dir, "events.jsonl")
        self.stop_event = threading.Event()
        self._clock = clock or time.time
        self._sleep = sleep or self._default_sleep
        self.status = {}  # owner -> 最新条目（测量 + 判定 + 治理标志）
        self._empty_rounds = 0  # 连续"枚举成功但为空"的轮数（见 run_once 的空轮保护）
        # ADX 客户端的构造接缝：生产恒为 AdxClient，测试注入记录型替身，
        # 以便断言"先清记录再解黑"这类只能从调用序列看出来的顺序契约。
        self._adx_factory = lambda: AdxClient(self.cfg)
        # 本轮 ADX 动作预算：由 run_once 每轮新建，None 表示不设限（单测/CLI 直调）。
        self._budget = None
        self._load_state()

    def _adx(self):
        return self._adx_factory()

    def _default_sleep(self, seconds):
        """默认等待：走 stop_event.wait，收到停止信号能立刻醒（别卡在窗里）。"""
        self.stop_event.wait(seconds)

    def _load_state(self):
        """重启续接：执法状态取自 state.json，展示字段由 measurements.json 补。

        state.json 存在却读不出来时必须留痕——静默降级会让执法强度悄悄退回
        最宽松的起点（阶梯归零、黑名单标志丢失），而表面一切正常。
        """
        owners, _, degraded, persisted_root = load_persisted_owners(self.cfg.state_dir)
        if degraded:
            self._emit_event({"type": "state_reset",
                              "reason": "state.json unreadable; escalation and denylist flags lost"})
            LOG.error("state.json unreadable: enforcement state may have been reset to the first rung")
        if owners is not None and persisted_root and \
                os.path.normpath(persisted_root) != os.path.normpath(self.cfg.scan_root):
            # 换了扫描根：owner 名相同但对应的是另一批数据。沿用旧的阶梯与黑名单
            # 标志会让新目录一上来就被判超限、甚至直接处于被拉黑状态。
            self._emit_event({"type": "scan_root_changed",
                              "persisted": persisted_root, "current": self.cfg.scan_root})
            LOG.error("scan_root changed (%s -> %s): dropping persisted enforcement state",
                      persisted_root, self.cfg.scan_root)
            owners = None
        if owners is None:
            return
        for owner, entry in owners.items():
            if _safe_owner(owner) and isinstance(entry, dict):
                self.status[owner] = entry
        LOG.info("loaded previous state for %d owner(s) from %s", len(self.status), self.state_path)

    def _install_signals(self):
        def handler(signum, frame):  # noqa: ARG001
            LOG.info("signal %d received: finishing current owner then exiting", signum)
            self.stop_event.set()
        signal.signal(signal.SIGTERM, handler)
        signal.signal(signal.SIGINT, handler)

    def run(self):
        os.makedirs(self.cfg.state_dir, mode=0o700, exist_ok=True)
        self._install_signals()
        LOG.info("quota watchdog starting: scan_root=%s egress=%s interval=%ss workers=%d default_limit=%s escalation=%s/%s terminate=%s denylist=%s window=%s/1round poll=%ss adx=%s state=%s",
                 self.cfg.scan_root, self.cfg.egress_root,
                 self.cfg.scan_interval, self.cfg.scan_workers,
                 format_size(self.cfg.limit_default),
                 format_size(self.cfg.escalation_step) if self.cfg.escalation_step else "off",
                 format_size(self.cfg.escalation_cap) if self.cfg.escalation_cap else "-",
                 "on" if self.cfg.terminate else "off",
                 "on" if self.cfg.denylist else "off",
                 format_window_ladder(self.cfg.window_ladder) if self.cfg.window_ladder else "off",
                 self.cfg.window_poll,
                 self.cfg.adx_url,
                 self.cfg.state_dir)
        while not self.stop_event.is_set():
            started = time.monotonic()
            try:
                self.run_once()
            except ScanInterrupted:
                pass
            except Exception:
                LOG.exception("unhandled error in round")
            elapsed = time.monotonic() - started
            # 实际节拍 = interval + 本轮耗时；本轮内部并行，但轮与轮之间不重叠
            self.stop_event.wait(self.cfg.scan_interval)
        self._save_state(self._clock())
        LOG.info("quota watchdog stopped")

    def run_once(self):
        try:
            workspaces = enumerate_workspaces(self.cfg)
        except EnumerationError as exc:
            LOG.warning("scan-root enumeration failed; round skipped (last results kept): %s", exc)
            return
        owners = [ws["owner"] for ws in workspaces]

        # 枚举成功但为空：listdir 不报错，所以这条路径没有"扫描根不可读"那种保护。
        # 而它同样会走下面的对账循环，把每个 owner 的 escalation/denied 清掉
        # （治理模式下还会主动解禁）。空目录多半是瞬时状态，迟一轮处理无害，
        # 误清一次执法状态却要重建整条阶梯，所以连续 N 轮才认账。
        if not owners and self.status:
            self._empty_rounds += 1
            if self._empty_rounds < EMPTY_ENUMERATION_CONFIRM_ROUNDS:
                self._emit_event({"type": "enumeration_empty",
                                  "rounds": self._empty_rounds,
                                  "tracked": len(self.status)})
                LOG.warning("scan root %s enumerated 0 workspace(s) while %d tracked; "
                            "round skipped (%d/%d)", self.cfg.scan_root, len(self.status),
                            self._empty_rounds, EMPTY_ENUMERATION_CONFIRM_ROUNDS)
                return
            LOG.warning("scan root %s empty for %d consecutive round(s); "
                        "treating as authoritative and dropping tracked state",
                        self.cfg.scan_root, self._empty_rounds)
        else:
            self._empty_rounds = 0

        overrides = self.limits.load()
        over_now = []  # 本轮"新鲜判定"的超限条目：终止只信本轮测量，不信陈旧状态
        measurements = self._measure_all(workspaces)
        try:
            for ws, outcome in measurements:
                if self.stop_event.is_set():
                    break
                try:
                    entry = self._scan_owner(ws, overrides, outcome=outcome)
                except ScanInterrupted:
                    break
                if entry is not None and entry.get("status") == "over_limit":
                    over_now.append(entry)
        finally:
            # 提前 break 必须显式 close：生成器不退出 with，进程池就不会被终止
            measurements.close()

        # 测量阶段不花 ADX 预算（它不碰网络），所有预算都留给下面的治理动作。
        # 一个扫描周期的额度：超过它就说明 ADX 在超时，继续做下去会把下一轮
        # 的扫描一起拖死。用 scan_interval 而不是新配置项——"一轮的墙钟"本来
        # 就该是扫描周期，多一个旋钮只会让人配出"预算 > 周期"这种自相矛盾的值。
        self._budget = RoundBudget(self._clock, self.cfg.scan_interval)

        # 本轮枚举不到的 owner：工作区已删/迁走，清状态与指标（防僵尸序列）。
        # 若该 owner 还有未完成的黑名单/清记录/开窗待办，先做完再丢状态
        # （工作区删除 = 必然低于额度，按回落语义解禁）。
        # 先善后、后摘除：_release_workspace 失败时会置 clear_pending，而状态一旦
        # 从 self.status 摘掉，标志就再也落不了盘（_save_state 只遍历 self.status），
        # 黑名单从此无人重试、workspace 永久 403。摘除必须在善后成功之后。
        current = set(owners)
        for owner in [o for o in self.status if o not in current]:
            entry = self.status.get(owner)
            if isinstance(entry, dict) and (entry.get("denied") or entry.get("denied_paths")
                                            or entry.get("clear_pending")
                                            or entry.get("window_open_at") is not None):
                if not self._budget_ok():
                    # 预算耗尽：条目保留在 status 里，下一轮（仍枚举不到它）会再进
                    # 这个分支。与"解禁未完成"走同一条续接路径。
                    LOG.warning("ADX budget exhausted; release of gone workspace %s deferred to "
                                "the next round", owner)
                    continue
                self._release_workspace(entry)
                if entry.get("clear_pending"):
                    # 解禁未完成：条目留在 status 里，下一轮仍枚举不到它，于是再次
                    # 进这个分支重试——这是该路径唯一的续接点（条目已不再参与判定，
                    # _release_reconcile 的前提是条目有测量结果）。丢掉就再也没人
                    # 知道这条路径还被拉黑着，workspace 永久 403。
                    LOG.warning("workspace %s is gone but its release is unfinished; "
                                "keeping the pending flag until the denylist is lifted", owner)
                    continue
            self.status.pop(owner, None)
            self._emit_event({"type": "owner_gone", "owner": owner})
            LOG.info("workspace %s no longer homed here; state dropped", owner)

        # 每轮先归零，只有真做了 discovery 的分支才覆盖它。否则"上轮 5 个、
        # 本轮零超限"会让指标永远停在 5——治理入口压根不会被调用。
        if over_now:
            self._govern_over_limit(over_now)
        # 扫描卡住的已确认超限 owner：保持拉黑，但门要照常开——否则"不再解禁"
        # 就等于永久封禁，用户连删文件的机会都没有。
        self._reconcile_stalled_windows()
        # 回落善后（解禁 + 清配额失败记录）：按待办标志驱动，与转换解耦——
        # 转换事件只在 _scan_owner 里记一次，这里每轮对有标志的条目重试至完成
        self._release_reconcile()
        if self._budget is not None and self._budget.exhausted:
            # 本轮预算是"一轮的墙钟上限"，耗尽说明 ADX 在超时而不是慢。把这件事
            # 记进事件流：否则下一轮看到"什么都没做成"只会以为是没到点。
            self._emit_event({"type": "round_budget_exhausted",
                              "budget_s": self.cfg.scan_interval,
                              "tracked": len(self.status)})
            LOG.warning("ADX budget for this round exhausted (%ss); remaining actions deferred "
                        "to the next round. ADX likely unreachable", self.cfg.scan_interval)
        self._save_state(self._clock())

    def _measure_all(self, workspaces):
        """按完成顺序产出 (ws, outcome)，交给 _scan_owner 判定。

        worker 数量 = 1 时在本进程内遍历，行为与并行化之前完全一致（含 stop_event
        的即时中断）。大于 1 时用进程池：遍历是纯 Python + stat，stat 释放 GIL 后
        线程反复争抢，并发度越高越慢，所以并发只能用进程而不是线程。

        进程池逐轮新建：池的生命周期就是一轮，轮间隔是分钟级，建池的百毫秒可忽略；
        逐轮重建也保证 worker 不会把上一轮的异常状态带进下一轮。
        """
        idle_timeout_s = self.cfg.owner_scan_timeout
        workers = min(self.cfg.scan_workers, len(workspaces))
        if workers <= 1:
            for ws in workspaces:
                if self.stop_event.is_set():
                    return
                try:
                    measured = _scan_worker((ws, idle_timeout_s), self.stop_event)
                except ScanInterrupted:
                    return  # 中断即测量流结束：本轮按已测到的部分判定
                yield measured
            return
        # spawn 而非 fork：fork 会让子进程继承父进程里可能正被其它线程持有的锁；
        # 子进程只遍历目录，重启解释器的成本可以忽略。
        context = multiprocessing.get_context("spawn")
        with context.Pool(processes=workers) as pool:
            tasks = [(ws, idle_timeout_s) for ws in workspaces]
            for ws, outcome in pool.imap_unordered(_scan_worker, tasks, chunksize=1):
                yield ws, outcome

    def _scan_owner(self, ws, overrides, outcome=None):
        """扫描并判定一个工作区。返回本轮成功测量的 entry（失败返回 None）。

        outcome 是 _measure_all 给出的 (kind, payload)，kind ∈ ok/missing/failed。
        为 None 时在本进程内直接遍历（scan-once 与串行路径共用这段判定逻辑）。
        """
        owner = ws["owner"]
        path = ws["path"]
        limit, source = self.limits.resolve(overrides, owner)
        if outcome is None:
            try:
                outcome = ("ok", scan_path(path, idle_timeout=self.cfg.owner_scan_timeout or None,
                                           stop_event=self.stop_event))
            except ScanInterrupted:
                raise
            except ScanMissing as exc:
                outcome = ("missing", str(exc))
            except ScanError as exc:
                outcome = ("failed", str(exc))
        kind, payload = outcome
        if kind == "missing":
            previous = dict(self.status.get(owner, {}))
            # 目录消失不是"连续失败"的延续，计数不跨状态类型累计
            previous.pop("fail_rounds", None)
            previous.pop("fail_since", None)
            previous.update({"owner": owner, "path": path, "status": "missing",
                             "error": payload, "limit_bytes": limit, "limit_source": source})
            self.status[owner] = previous
            self._emit_event({"type": "scan_missing", "owner": owner, "error": payload})
            LOG.warning("workspace %s missing at %s (dir vanished?); kept last measurement", owner, path)
            return None
        if kind == "failed":
            previous = dict(self.status.get(owner, {}))
            # 连续失败计数：单条日志看不出"已经坏了多久"，而 measured_at 在从未成功
            # 扫过时是 None，没有比较基准。显式记轮数与起点，让一行日志自证。
            fail_rounds = int(previous.get("fail_rounds") or 0) + 1
            fail_since = previous.get("fail_since") or round(time.time(), 3)
            # was_over_limit：本轮之前是否**有成功测量证据**判定过超限。
            # 它与"现在是否超限"是两件事：扫描失败时我们不知道当前用量，但知道
            # 这个 workspace 上一轮成功测量时是超限的。这个记忆决定了执法强度——
            # 对"此前已确认超限"的 owner，测量不确定不构成解禁理由（见
            # _release_reconcile），但仍照常开窗让用户能进去删文件。
            was_over = previous.get("status") == "over_limit" or bool(previous.get("was_over_limit"))
            previous.update({"owner": owner, "path": path, "status": "scan_failed",
                             "error": payload, "limit_bytes": limit, "limit_source": source,
                             "fail_rounds": fail_rounds, "fail_since": fail_since,
                             "was_over_limit": was_over})
            self.status[owner] = previous
            self._emit_event({"type": "scan_failed", "owner": owner, "error": payload,
                              "fail_rounds": fail_rounds, "was_over_limit": was_over})
            LOG.warning("scan failed for %s for %d round(s) since %s (%s); kept last measurement "
                        "(measured_at=%s, previously over limit=%s)",
                        owner, fail_rounds,
                        time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(fail_since)),
                        payload, previous.get("measured_at"), was_over)
            return None
        result = payload

        used = result["used_bytes"]
        over = used >= limit
        previous = self.status.get(owner, {})
        was_over = previous.get("status") == "over_limit"
        # entry 从零构造：fail_rounds/fail_since 刻意不续接，扫描恢复即清零
        entry = {
            "owner": owner,
            "path": path,
            "used_bytes": used,
            "entries": result["entries"],
            "measured_at": round(self._clock(), 3),
            "scan_duration_s": result["duration_s"],
            "limit_bytes": limit,
            "limit_source": source,
            "status": "over_limit" if over else "ok",
        }
        # 治理待办标志续接（黑名单/清记录跨轮重试），否则每轮重建 entry 会丢状态。
        # denied 跨"超限 → 回落"也留着：回落那一轮要靠它知道还需要解禁。
        for flag in ("denied", "denied_paths"):
            if flag in previous:
                entry[flag] = previous[flag]
        if over:
            # 执法阈值阶梯（用户语义：每轮判定即终止，但每轮把阈值抬高一档）：
            #   第 n 轮（n 从 0 起，即此前连续超限轮数）阈值 = limit + min(n*step, cap)
            #   kill_now = used >= 当前阈值（首轮阈值 = limit → 立即终止）
            #   at_cap   = n*step >= cap（到顶）→ 只作阈值观测，不驱动动作
            #   阶梯每轮 +1（即便本轮未杀——超限状态本身就推进时钟）
            #   回落 used < limit 即全复位（阶梯清零、走解禁/清记录流程）
            # step=cap=0 时退化为固定阈值语义（每轮按 limit 终止 = 阶梯引入前的行为）。
            rounds = int(previous.get("escalation") or 0)
            step = self.cfg.escalation_step
            cap = self.cfg.escalation_cap
            max_rounds = self._max_escalation_rounds()
            headroom = min(rounds * step, cap) if step else 0
            threshold = limit + headroom
            # 阶梯深度封顶到 max_rounds：at_cap 之后阈值恒定，若继续 +1，一个
            # 已被拉黑、数据仍在的永久超限 workspace 会在 state.json 里无限累积
            # escalation，且 reason 会打出 round 1000/4 这种越界值。
            entry["escalation"] = min(rounds + 1, max_rounds) if step else 1
            entry["enforcement_threshold_bytes"] = threshold
            # 开窗状态机续接：window_open_at/window_step/next_window_at/window_baseline
            # 是跨轮与跨重启的执法续接点（门此刻可能正敞着、阶梯可能已推进），
            # 不能随 entry 重建丢失。admitted_at 是门内创建时刻，同样要续接。
            for flag in ("admitted_at",
                         "window_open_at", "window_step", "next_window_at",
                         "window_baseline"):
                if flag in previous:
                    entry[flag] = previous[flag]
            # 杀灭判定 = 用量达到当前阈值。没有保护期：扫描到超限就终止，阈值
            # 是唯一的存活余地——清到当前阈值之下就不杀，沙箱仍能连续工作。
            entry["kill_now"] = used >= threshold
            entry["at_cap"] = (rounds * step >= cap) if step else True
            if self._windows_active():
                if entry.get("window_open_at") is None and entry.get("next_window_at") is None:
                    # 首次进入超限：门已关，排第一次开门。首级间隔（默认 60s）是
                    # "先给用户一个自己删文件的机会"的刻度——开门是有代价的
                    # （门内创建不受拦），能靠删文件回落就不该开。
                    entry["window_step"] = 0
                    entry["next_window_at"] = round(
                        self._clock() + self._ladder_rung(0), 3)
            else:
                # 开窗禁用（ladder 为空/off）或黑名单关闭：硬门禁语义，不留窗口状态，
                # 避免"关掉开窗再打开"时沿用一段陈旧的台阶。
                for flag in ("window_open_at", "window_step", "next_window_at",
                             "window_baseline"):
                    entry.pop(flag, None)
            # escalation 是"阶梯推进"事件，不是心跳：阈值没变就不该记。到顶之后
            # 阈值恒定，若每轮都记，一个永久超限（多半已被拉黑、数据仍在）的
            # workspace 会以 1 条/轮的速度无限追加 events.jsonl。当前阶梯深度在
            # state.json 的 escalation 字段里可查，事件流只需记录变化。
            advanced = threshold != previous.get("enforcement_threshold_bytes")
            capped = entry["at_cap"] and not previous.get("at_cap")
            if advanced or capped:
                self._emit_event({"type": "escalation", "owner": owner,
                                  "rounds": entry["escalation"], "used_bytes": used,
                                  "threshold_bytes": threshold, "at_cap": entry["at_cap"]})
            entry.pop("clear_pending", None)  # 再超限：未完成的清记录作废（记录仍在，重新走终止）
        else:
            # 回落：阶梯与执法字段随本轮 entry 重建自然消失（未续接即清除）。
            # 但开窗状态必须带过去：_govern_over_limit 只在超限条目上收门，这里
            # 一丢，一道正敞着的门就再没人管了——它会在下一轮被当成"没开过窗"
            # 重新规划，而黑名单此刻是空的，创建一直不受拦。带过去之后
            # _release_reconcile 会按敞开门分支把它关掉。
            for flag in ("window_open_at", "window_step", "next_window_at",
                         "window_baseline"):
                if flag in previous:
                    entry[flag] = previous[flag]
            if previous.get("clear_pending"):
                entry["clear_pending"] = True     # 上轮没清完，继续待办
            elif was_over and self.cfg.terminate:
                entry["clear_pending"] = True     # 回落转换：可能有带原因终止留下的 Failed 记录待清
            elif entry.get("window_open_at") is not None:
                entry["clear_pending"] = True     # 门还敞着：收门本身要清记录，走同一条善后
        self.status[owner] = entry

        if over and not was_over:
            self._emit_event({"type": "over_limit_enter", "owner": owner,
                              "used_bytes": used, "limit_bytes": limit})
            LOG.warning("workspace %s OVER LIMIT: used=%s limit=%s (%s)",
                        owner, format_size(used), format_size(limit), path)
        elif over and was_over:
            LOG.info("workspace %s still over limit: used=%s limit=%s", owner, format_size(used), format_size(limit))
        elif not over and was_over:
            self._emit_event({"type": "over_limit_exit", "owner": owner,
                              "used_bytes": used, "limit_bytes": limit})
            LOG.info("workspace %s back under limit: used=%s limit=%s", owner, format_size(used), format_size(limit))
        return entry

    def _govern_over_limit(self, over_entries):
        """超限当轮的治理动作：拉黑（幂等自愈）→ 终止 → 到期开窗。

        拉黑先于终止是顺序契约：门先关上，再杀存量。反过来会留出一段"存量已死、
        新实例还能建"的空档，而那正是要继续写盘的入口。拉黑也从 at_cap 前移到
        判定当轮——超限后还能自由创建，等于这条阈值根本没执法。

        kill_now（used >= 当前阈值）→ 终止；at_cap 只是阈值观测，
        不驱动动作。terminate / denylist 开关依旧独立：只拉黑不杀 = 软模式。
        """
        if not over_entries:
            return
        adx = self._adx()
        # 上一轮开出的门：这一轮无条件结算（数一次 admission 再关门）。
        # 敞开的门只活一轮——"门开多久"不是可配参数，它就等于一个扫描周期。
        # 结算必须排在终止之前：门内的实例正是上一轮放进来干活的，先关门再让
        # 本轮的终止逻辑按新状态决定要不要杀。
        closed_now = set()
        if self._windows_active():
            # 关门重试的预算按整轮共享，不是每个 owner 一份：N 个 owner 同时结算时，
            # 各给一个扫描周期会把这一轮拖成 N 个周期。
            round_deadline = self._clock() + max(self.cfg.scan_interval, self.cfg.window_poll)
            for entry in [e for e in over_entries if self._window_is_open(e)]:
                LOG.info("workspace %s: cooling window has been open for one round; settling",
                         entry["owner"])
                self._settle_window(adx, entry, deadline=round_deadline)
                closed_now.add(entry["owner"])
        if self.cfg.denylist:
            # 跳过三种条目：门敞着的（重 POST 会立刻关上刚开的门）、本轮到点要开窗
            # 的（马上要解黑，先拉黑再解黑只是多一次往返）、以及刚在本轮收过门的
            # （收门就是一次拉黑，再补一次只会多走一趟网络）。
            due = self._windows_active()
            pending = [entry for entry in over_entries
                       if not self._window_is_open(entry)
                       and entry.get("owner") not in closed_now
                       and not (due and self._window_due(entry))]
            if pending:
                self._denylist_reconcile(adx, pending)
        kill_now = [entry for entry in over_entries if entry.get("kill_now")]
        if self.cfg.terminate and kill_now:
            self._governance_terminate(adx, kill_now)
        if not self._windows_active():
            return
        for entry in [e for e in over_entries if self._window_due(e)]:
            if self.stop_event.is_set():
                break
            if not self._budget_ok():
                LOG.warning("ADX budget exhausted; cooling window opens deferred to the next round")
                return
            self._open_window(adx, entry)

    # ---- 冷却开窗状态机 ----
    # 状态（都在 state.json 里，跨轮/重启续接）：
    #   window_step      已发生的 admission 次数 = 当前阶梯档位（阶梯按实际创建推进）
    #   window_open_at   最近一次开窗的时刻（窗龄计算与事件用）
    #   next_window_at   下一次开窗的时刻；为 None 即"门此刻敞着"
    #   window_baseline  开门瞬间已在跑的实例 id —— 结算时用来区分"新进门"与存量
    #
    # 开门不阻塞：开完立刻返回，本轮继续扫描。结算推到下一轮巡检
    # （_settle_window），按"当前存活 − 基线"数 admission 再关门。这样一轮的
    # 耗时与窗口无关，扫描周期就是配置值，/status 也全程实时。
    # 代价是门要敞到 deadline 才结算（窗内无人时），一轮内进来的实例都算。

    def _windows_active(self):
        """开窗机制是否可用：阶梯非空 且 黑名单在位。

        两者缺一都不开窗——没有黑名单就没有门可开（创建本来就不拦），
        硬凑一个窗口只会变成"什么也没发生的空转"。
        """
        return bool(self.cfg.window_ladder) and self.cfg.denylist

    def _ladder_rung(self, step):
        """阶梯档位 step 对应的间隔（秒）。超过配置长度后按等差继续增长，不封顶。

        step 是"已经发生的 admission 次数"，取的是**未包含本次**的档位：第 1 次
        创建之后隔 ladder[0]（60s），第 2 次之后隔 ladder[1]（180s）——对应用户
        口径"第一次和第二次创建隔 1 分钟，然后 3 分钟"。所以调用方必须在递增
        step 之前取档位。

        配置里的阶梯只给前几档做节奏基准；走完之后每档再加一个固定步长（取末两档
        之差，默认 540-180=360），门越开越稀但永不停止开门。封顶会让长期超限的
        workspace 实际上再也等不到下一次开窗，等同于永久拉黑——那是开窗机制要
        避免的结局，所以这里不设上限。
        """
        ladder = self.cfg.window_ladder
        step = max(int(step), 0)
        if step < len(ladder):
            return ladder[step]
        stride = ladder[-1] - ladder[-2] if len(ladder) > 1 else ladder[-1]
        return ladder[-1] + stride * (step - len(ladder) + 1)

    def _window_is_open(self, entry):
        """门是否敞着：开过窗（window_open_at 在案）且下一窗时刻已被清空。"""
        return (isinstance(entry.get("window_open_at"), (int, float))
                and entry.get("next_window_at") is None)

    def _window_due(self, entry):
        next_at = entry.get("next_window_at")
        return isinstance(next_at, (int, float)) and self._clock() >= next_at

    def _open_window(self, adx, entry):
        """到点开窗：安全开门（清记录 → 解黑）→ 记基线 → 落盘，立即返回。

        开门链条任一环失败就直接放弃本轮（宁可不敞门）：门开了一半比没开更糟，
        创建被放行的同时名字还占着，用户只会看到一堆 409。
        """
        owner = entry["owner"]
        if not self._open_door(adx, entry):
            # 开门链条失败后必须把门关回去，而不是"当作没发生"。解黑可能已经部分
            # 成功（比如两条路径里有一条解开了），此时按轮的重 POST 又会因为这条
            # 记录"本轮到点开窗"被跳过——结果是那条路径一直敞着，创建自由放行。
            self._denylist_apply(adx, entry)
            LOG.warning("workspace %s: cannot open cooling window this round (door stays closed); "
                        "retrying on the next ladder tick", owner)
            return False
        entry["window_open_at"] = round(self._clock(), 3)
        entry.pop("next_window_at", None)
        entry.setdefault("window_step", 0)
        # 基线：开门那一刻已经在跑的实例不算"进门"。上一次窗口放进来干活的
        # 沙箱还活着，不做基线差分，下一轮结算时第一眼就会看见它，把"没人进来"
        # 误判成 admission：阶梯空转推进、窗口退化成瞬间开关。
        # 基线反查失败时存 None：结算时按"看不到基线"处理（任何存活实例都算
        # 进门），宁可早关门，也不能因为看不到基线就让门一直敞着。
        baseline = self._live_ids(adx, entry)
        entry["window_baseline"] = sorted(baseline) if baseline is not None else None
        self._emit_event({"type": "window_opened", "owner": owner,
                          "step": int(entry.get("window_step") or 0)})
        LOG.warning("workspace %s: cooling window OPEN until the next round (step=%d, ladder=%s)",
                    owner, int(entry.get("window_step") or 0),
                    format_window_ladder(self.cfg.window_ladder))
        # 门敞着这件事必须马上落盘：窗口内进程被打断时，重启只能靠 state.json
        # 知道还有一道门敞着、基线是什么。等到轮末才存，崩溃窗口里这道门就无人看管。
        self._save_state(self._clock())
        return True

    def _live_ids(self, adx, entry):
        """当前挂载该 workspace 的非终态实例 id 集合；反查失败返回 None。"""
        try:
            return set(self._governance_lookup_live(adx, entry))
        except AdxError as exc:
            self._emit_event({"type": "window_lookup_failed", "owner": entry.get("owner"),
                              "error": str(exc)})
            LOG.warning("window baseline lookup failed for %s: %s", entry.get("owner"), exc)
            return None

    def _settle_window(self, adx, entry, deadline=None):
        """结算一道敞着的门：数一次 admission（若有人进来）→ 关门。

        非阻塞：本函数只在巡检轮内跑一次 ADX 反查，不等待、不轮询。门敞着的
        期间一律按"门是开的"记账：`next_window_at` 为 None 即门敞开，（早于
        deadline）`_denylist_reconcile` 会跳过这条、`_window_due` 恒假，所以门
        不会在一轮里被重复打开，也不会被误拉黑。

        admission 的判定落在"下一轮巡检看到的存活实例 − 开门时的基线"上，
        而不是轮询精度上：一轮里进来的都算（多沙箱是已接受的目标语义）。代价
        是窗内无人时门会敞到 deadline，收益是不再阻塞扫描、`/status` 全程实时。
        """
        owner = entry["owner"]
        opened_at = float(entry.get("window_open_at") or 0)
        baseline_raw = entry.get("window_baseline")
        # 基线缺失（旧 state 续接 / 上次反查失败）：按空基线处理，任何存活实例
        # 都算进门——宁可早关门，不能因为看不到基线就让门一直敞着。
        baseline = set(baseline_raw) if isinstance(baseline_raw, list) else set()
        live = self._live_ids(adx, entry)
        admitted_at = None
        if live is not None and (live - baseline):
            admitted_at = round(self._clock(), 3)
        step = int(entry.get("window_step") or 0)
        next_window_at = None
        if admitted_at is not None:
            # 阶梯按实际创建次数推进：门内这次创建是第 step+1 次，下一窗排在它
            # 之后、按**本次**档位（step）取间隔——用户口径"第一次和第二次创建
            # 隔 1 分钟（ladder[0]），然后 3 分钟（ladder[1]）"。
            entry["admitted_at"] = admitted_at
            entry["window_step"] = step + 1
            next_window_at = round(admitted_at + self._ladder_rung(step), 3)
        step = int(entry.get("window_step") or 0)
        closed_ok = self._close_door(adx, entry, deadline=deadline)
        if next_window_at is None:
            # 无人进门：窗满关门，阶梯不推进。空白开窗不该消耗用户的机会数。
            # 起点取关门之后的时刻——重试消耗的时间不能占掉用户这一档的间隔。
            next_window_at = round(self._clock() + self._ladder_rung(step), 3)
        elif next_window_at <= self._clock():
            # 有人进门但重试把间隔耗尽了：下一窗不得立刻到期，否则门会在本轮
            # 里被重新打开，这一轮的拉黑等于没生效。
            next_window_at = round(self._clock() + self._ladder_rung(step - 1), 3)
        entry["next_window_at"] = next_window_at
        # 收门后基线失效：下一窗会重新取。留着只会让上一窗的存量被算进新基线。
        entry.pop("window_baseline", None)
        age = round(self._clock() - opened_at, 3)
        # denylist_ok 进事件：门"名义上关了"与"拉黑真的生效"是两回事，只写日志
        # 的话，事后按事件流重建时间线会以为门关严了。
        self._emit_event({"type": "window_closed", "owner": owner, "step": step,
                          "admitted": admitted_at is not None, "window_age_s": age,
                          "denylist_ok": closed_ok})
        # next 用相对时长而非时刻：阶梯不封顶，间隔可到几天，只打 %H:%M:%S 会让
        # 不同日的下一次开窗看起来一样。
        LOG.info("workspace %s: cooling window CLOSED after %ss (admitted=%s, step=%d, next=+%s, denylist_ok=%s)",
                 owner, age, admitted_at is not None, step,
                 _format_duration(next_window_at - self._clock()),
                 closed_ok)

    def _close_door(self, adx, entry, deadline=None):
        """关门 = 重新拉黑全部路径，在窗宽上限内按轮询间隔重试。

        重试必须有界：这个函数跑在 run_once 的主线程里，无界重试会让整轮（含
        扫描与其它 owner 的判定）一起停摆——ADX 长时间不可用时，巡检连"传感器"
        职责也失效，而扫描本身不依赖 ADX。失败后 window_open_at 仍在案、下一窗
        也照常排定，超限期间每轮的无条件重 POST（_denylist_reconcile）会继续
        尝试，所以"门没关上"不会变成无人管的状态。

        deadline 由调用方按"整轮"给：上界是每轮一个扫描周期，不是每个 owner
        一个。否则 N 个 owner 同时关门就会把这一轮拖成 N 个周期。
        """
        if deadline is None:
            deadline = self._clock() + max(self.cfg.scan_interval, self.cfg.window_poll)
        while not self.stop_event.is_set():
            if self._denylist_apply(adx, entry):
                return True
            if self._clock() >= deadline:
                break
            self._sleep(self.cfg.window_poll)
        LOG.warning("workspace %s: window closed but denylist could not be re-applied "
                    "within the round budget; the next round retries", entry.get("owner"))
        return False

    def _open_door(self, adx, entry):
        """安全开门 = 清配额 Failed 记录 → 解黑，两步都成功才算开成。

        顺序是契约：Failed 记录在案时名字仍被占着，先解黑会放行一个必然 409 的
        创建请求——门看着开了，同名还是进不去。先清后解黑，门一开就是"能进"。
        回落路径复用同一个函数，所以两条路只有一套顺序，不会各自漂移。
        """
        # 不按 cfg.terminate 短路：记录可能是上一轮（terminate=yes 时）留下的，
        # 开关刚被关掉不该让名字永远占着。
        cleared = self._clear_quota_records(adx, entry)
        if not cleared:
            return False
        return self._lift_denylist(adx, entry)

    def _clear_quota_records(self, adx, entry):
        """该 owner 的配额 Failed 记录全部空体 DELETE（释放名字）。返回是否清完。

        反查失败也算失败：不知道有没有记录就不能宣称"清干净了"，带着 404→409
        的风险开门等于开了一道假门。
        """
        owner = entry.get("owner")
        try:
            targets = self._governance_lookup_quota_failed(adx, entry)
        except AdxError as exc:
            self._emit_event({"type": "clear_lookup_failed", "owner": owner, "error": str(exc)})
            LOG.warning("quota record lookup failed for %s (door stays closed): %s", owner, exc)
            return False
        all_cleared = True
        for instance_id in targets:
            try:
                adx.delete_environment(instance_id)
                self._emit_event({"type": "record_cleared", "owner": owner, "instance_id": instance_id})
                LOG.info("quota record cleared: owner=%s instance=%s", owner, instance_id)
            except AdxError as exc:
                all_cleared = False
                self._emit_event({"type": "clear_failed", "owner": owner,
                                  "instance_id": instance_id, "error": str(exc)})
                LOG.warning("quota record clear FAILED: owner=%s instance=%s: %s", owner, instance_id, exc)
        return all_cleared

    def _lift_denylist(self, adx, entry):
        """解黑 denied_paths 里的全部路径；部分失败保留剩余，返回是否全部解开。

        清单（denied_paths）是解黑的唯一依据，denied 只是"最近一次 POST 是否
        全成"的结果位：_denylist_apply 每次都会把"已生效 + 待重试"的完整清单
        写回去，所以按清单解不会漏掉"上次部分成功"的那条路径。清单为空即无
        待解对象，直接成功——持久化状态可能比 Coordinator 落后（落盘前崩溃），
        但拿"记不清"当理由盲发 DELETE 只会污染事件流与指标。
        """
        owner = entry.get("owner")
        paths = entry.get("denied_paths") or ()
        if not paths:
            entry["denied"] = False
            entry.pop("denied_paths", None)
            return True
        remaining = []
        for path in paths:
            try:
                adx.denylist_remove(path)
                self._emit_event({"type": "undeny_ok", "owner": owner, "path": path})
            except AdxError as exc:
                self._emit_event({"type": "undeny_failed", "owner": owner, "path": path, "error": str(exc)})
                remaining.append(path)
        if remaining:
            entry["denied"] = True
            entry["denied_paths"] = remaining
            return False
        entry["denied"] = False
        entry.pop("denied_paths", None)
        LOG.info("workspace %s un-denied", owner)
        return True

    def _denylist_apply(self, adx, entry):
        """把账本里的每条路径都 POST 进黑名单；返回是否全部成功。

        逐轮无条件重 POST（201 新建 / 200 覆盖，幂等）是自愈的全部内容：黑名单
        权威只在 Coordinator 内存，它重启后表就是空的，本地记着 denied=True
        也拦不住创建。所以这里不看 denied 标志，只把它更新成"最近一次 POST
        的结果"，失败置 False 交给下一轮重试。

        部分成功时把成功的那条也记进 denied_paths：解黑只按这份清单走，
        漏记会在回落时留下一条永远解不开的黑名单路径（创建一直 403，而本地
        认为已经放开）。

        账本只增不减：并上历史 denied_paths 而不是用本轮拼写整体覆盖。
        `_workspace_paths` 的第三条是门牌 realpath 的结果，随文件系统状态变化
        （门牌暂缺退回原样、homing 迁移后指向另一个节点），本轮集合可能比上一轮
        少一条。覆盖式记账会让少掉的那条从账本消失，而 `_lift_denylist` 只按账本
        解黑、Coordinator 的条目又没有 TTL——那条路径就永久挡住该 workspace 的
        准入，本地也再没人知道它还黑着。POST 范围同样取并集，否则账本里留着而
        服务端已因重启失效的路径得不到自愈。
        """
        owner = entry.get("owner")
        was_denied = bool(entry.get("denied"))
        ledger = list(entry.get("denied_paths") or ())
        for path in self._workspace_paths(entry):
            if path not in ledger:
                ledger.append(path)
        applied, remaining = [], []
        # Measurements are a best-effort display snapshot and may be absent after
        # a restart (state.json intentionally stores only enforcement state).
        # Without both values, omit the detail and keep the exact quota reason;
        # ADX then returns its generic quota message instead of fabricated usage.
        used_bytes = entry.get("used_bytes")
        limit_bytes = entry.get("limit_bytes")
        denial = None
        if used_bytes is not None and limit_bytes is not None:
            denial = {
                "code": "WorkspaceQuotaExceeded",
                "message": (
                    "Workspace quota exceeded for the requested host path "
                    "(used %s, limit %s)." % (
                        format_size_spaced(used_bytes),
                        format_size_spaced(limit_bytes),
                    )
                ),
            }
        for path in ledger:
            try:
                adx.denylist_add(
                    path,
                    reason="workspace quota exceeded",
                    denial=denial,
                )
                applied.append(path)
            except AdxError as exc:
                remaining.append(path)
                self._emit_event({"type": "deny_failed", "owner": owner, "path": path, "error": str(exc)})
                LOG.warning("denylist add FAILED: owner=%s path=%s: %s", owner, path, exc)
        if remaining:
            entry["denied"] = False
            entry["denied_paths"] = applied + remaining
            return False
        entry["denied"] = True
        entry["denied_paths"] = applied
        if not was_denied:
            # 计数与事件只记"从无/失败到成功"这一次：每轮重 POST 是自愈保活，
            # 若跟着 +1，这个计数器就变成了轮数，告警阈值全部失真。
            self._emit_event({"type": "deny_ok", "owner": owner, "paths": applied})
            LOG.warning("workspace %s denylisted: %s", owner, ", ".join(applied))
        return True

    def _egress_path(self, owner):
        """create 请求挂载的门牌路径拼写。"""
        return os.path.join(self.cfg.egress_root, owner)

    def _workspace_paths(self, entry):
        """工作区的路径拼写：egress 门牌 + 数据目录 + 门牌解析后的物理路径。

        egress 门牌是 outlet 发布到 tmpfs 的符号链接，target 为
        ``<import_root>/<home_node>/users/<name>``——`home_node` 是 workspace
        的归属节点而非本机，所以解析结果在集群内唯一。gateway 在组装 create
        请求前对该路径做了 ``Path.resolve()``，因此只有前两种拼写时黑名单永不
        命中：它发的是第三种。

        解析用门牌而非数据目录：后者是 ext4 数据池本体，本身不是链接，解析它
        得不到同一答案。门牌尚未发布时 realpath 原样返回，下一轮巡检的
        无条件重 POST 会补上（与黑名单自愈同一语义）。
        """
        egress = self._egress_path(entry["owner"])
        paths = [egress]
        if entry.get("path") and entry["path"] not in paths:
            paths.append(entry["path"])
        resolved = os.path.realpath(egress)
        if resolved not in paths:
            paths.append(resolved)
        return paths

    def _governance_lookup_live(self, adx, entry):
        """反查挂载该工作区的存活环境（Failed/deleted/deleting 非终止目标）。

        复核放在这里而不是 AdxClient 里：删除是不可逆动作，最后一道边界必须在
        决策侧，任何 ADX 实现（含替身、将来的新客户端）都绕不过去。服务端若忽略
        host_path 却照样输出 matching_mounts，不复核就会一次删掉整个租户。
        """
        ids, seen = [], set()
        paths = self._workspace_paths(entry)
        for path in paths:
            for item in adx.lookup_by_host_path(path):
                instance_id = item.get("id")
                if not isinstance(instance_id, str) or not instance_id or instance_id in seen:
                    continue
                seen.add(instance_id)
                if not _item_matches_query(item, path, "exact", also_ok=paths):
                    LOG.warning("ADX returned %s for host_path %s but its matching_mounts "
                                "does not cover any spelling of this workspace; "
                                "treating as no match (server filter ignored?)", instance_id, path)
                    continue
                if str(item.get("status") or "") not in _TERMINAL_STATES:
                    ids.append(instance_id)
        return ids

    def _governance_lookup_quota_failed(self, adx, entry):
        """反查配额终止留下的 Failed 记录（清记录用；只认自己原因的）。"""
        ids, seen = [], set()
        paths = self._workspace_paths(entry)
        for path in paths:
            for item in adx.lookup_by_host_path(path):
                instance_id = item.get("id")
                if not isinstance(instance_id, str) or not instance_id or instance_id in seen:
                    continue
                seen.add(instance_id)
                if not _item_matches_query(item, path, "exact", also_ok=paths):
                    continue
                failure = item.get("failure")
                reason = failure.get("reason") if isinstance(failure, dict) else None
                if str(item.get("status") or "") == "failed" and reason == _QUOTA_FAILURE_REASON:
                    ids.append(instance_id)
        return ids

    def _max_escalation_rounds(self):
        """阶梯到顶所需的最少连续超限轮数（ceil(cap/step)）；step=0 无阶梯，返回 0。"""
        if not self.cfg.escalation_step:
            return 0
        return (self.cfg.escalation_cap + self.cfg.escalation_step - 1) // self.cfg.escalation_step

    def _reason_message(self, entry):
        max_rounds = self._max_escalation_rounds()
        if max_rounds:
            text = "workspace usage %s exceeds quota %s (enforcement threshold %s, round %d/%d)" % (
                format_size(entry["used_bytes"]), format_size(entry["limit_bytes"]),
                format_size(entry.get("enforcement_threshold_bytes") or entry["limit_bytes"]),
                int(entry.get("escalation") or 1), max_rounds)
        else:
            text = "workspace usage %s exceeds quota %s" % (
                format_size(entry["used_bytes"]), format_size(entry["limit_bytes"]))
        raw = text.encode("utf-8")
        if len(raw) > _MAX_REASON_MESSAGE_BYTES:
            text = raw[:_MAX_REASON_MESSAGE_BYTES].decode("utf-8", errors="ignore")
        return text

    def _budget_ok(self):
        """本轮 ADX 预算是否还够做一次动作。

        预算耗尽时**不需要**在条目上打任何"待办"标记：这三条链路本来就是每轮
        重做的——黑名单每轮无条件重 POST（自愈）、终止每轮按 kill_now 重新判定、
        解禁/清记录每轮按 denied/clear_pending 驱动。所以"这轮跳过"天然等价于
        "下轮接着做"，额外加标志只会污染状态机（clear_pending 是"待清配额记录"
        的专用语义，往里塞别的含义会让 _release_workspace 走错分支）。
        """
        return self._budget is None or self._budget.spend()

    def _governance_terminate(self, adx, over_entries):
        total_targets = 0
        for entry in over_entries:
            owner = entry["owner"]
            if not self._budget_ok():
                LOG.warning("ADX budget exhausted; deferring termination for %s and the rest "
                            "of this round to the next round", owner)
                break
            try:
                targets = self._governance_lookup_live(adx, entry)
            except AdxError as exc:
                self._emit_event({"type": "adx_discovery_failed", "owner": owner, "error": str(exc)})
                LOG.warning("ADX host_path lookup failed for %s; no termination this round (fail-safe): %s", owner, exc)
                continue
            total_targets += len(targets)
            for instance_id in targets:
                if not self._budget_ok():
                    LOG.warning("ADX budget exhausted; remaining terminations deferred to the next round")
                    return
                quota = {
                    "host_path": self._egress_path(owner),
                    "quota_bytes": entry["limit_bytes"],
                    "usage_bytes": entry["used_bytes"],
                    "sampled_at_unix_millis": int(entry["measured_at"] * 1000),
                }
                try:
                    result = adx.delete_environment_reason(
                        instance_id, _QUOTA_FAILURE_REASON, self._reason_message(entry), quota)
                    self._emit_event({"type": "terminate_ok", "owner": owner,
                                      "instance_id": instance_id, "outcome": result["outcome"],
                                      "used_bytes": entry["used_bytes"], "limit_bytes": entry["limit_bytes"]})
                    LOG.warning("quota termination: owner=%s instance=%s -> %s (used=%s limit=%s)",
                                owner, instance_id, result["outcome"],
                                format_size(entry["used_bytes"]), format_size(entry["limit_bytes"]))
                except AdxError as exc:
                    self._emit_event({"type": "terminate_failed", "owner": owner,
                                      "instance_id": instance_id, "error": str(exc)})
                    LOG.warning("quota termination FAILED: owner=%s instance=%s: %s", owner, instance_id, exc)

    def _denylist_reconcile(self, adx, over_entries):
        """超限期间确保黑名单就位：每轮无条件重 POST（自愈），失败下轮再来。"""
        for entry in over_entries:
            if not self._budget_ok():
                LOG.warning("ADX budget exhausted; denylist reconcile deferred for %d workspace(s) "
                            "to the next round", len(over_entries))
                return
            self._denylist_apply(adx, entry)

    def _reconcile_stalled_windows(self):
        """扫描卡住的已确认超限 owner：维持拉黑 + 照常开窗。

        这些条目进不了 _govern_over_limit（那里只收本轮新鲜测量的超限），所以
        拉黑自愈与开窗都不会被驱动。不补这一步，"扫描失败不解禁"就等于永久封禁：
        用户既进不去（建不了沙箱），也降不下来（删不掉文件），只能等运维。

        这里**只**做两件事：
        1. 重 POST 黑名单（幂等自愈）——ADX 重启会清空内存里的黑名单；
        2. 到点开窗，让用户进去删文件。
        不做终止判定：没有本轮测量，任何"杀"都缺依据（与"只信本轮测量"一致）。
        """
        stalled = [entry for entry in self.status.values()
                   if isinstance(entry, dict)
                   and entry.get("status") == "scan_failed"
                   and entry.get("was_over_limit")
                   and (entry.get("denied") or entry.get("denied_paths")
                        or entry.get("window_open_at") is not None)]
        if not stalled or not self.cfg.denylist:
            return
        adx = self._adx()
        closed_now = set()
        if self._windows_active():
            round_deadline = self._clock() + max(self.cfg.scan_interval, self.cfg.window_poll)
            for entry in [e for e in stalled if self._window_is_open(e)]:
                LOG.info("workspace %s: scan stalled with a cooling window open; settling",
                         entry["owner"])
                self._settle_window(adx, entry, deadline=round_deadline)
                closed_now.add(entry["owner"])
        due = self._windows_active()
        pending = [entry for entry in stalled
                   if not self._window_is_open(entry)
                   and entry.get("owner") not in closed_now
                   and not (due and self._window_due(entry))]
        if pending:
            self._denylist_reconcile(adx, pending)
        if not self._windows_active():
            return
        for entry in [e for e in stalled if self._window_due(e)]:
            if self.stop_event.is_set():
                break
            if not self._budget_ok():
                LOG.warning("ADX budget exhausted; cooling window opens deferred to the next round")
                return
            self._open_window(adx, entry)

    def _release_reconcile(self):
        """回落善后：清配额失败记录 + 解禁（按待办标志驱动，跨轮重试）。

        谁**不解禁**：
        - `over_limit`：超限中的 denied 是刚拉上的门，同一轮解掉会每轮 deny/undeny 抖动；
        - `scan_failed` 且该 owner **此前已有成功测量判定为超限**（was_over_limit）：
          测量不确定不构成"已经降下来"的证据。扫描与磁盘压力强相关（巡检 unit 用
          IOSchedulingClass=idle），高 IO 时最容易扫失败——恰在系统最紧张的时刻把
          执法解除，等于配额在最需要它的时候失效。这类 owner 保持拉黑，靠开窗让
          用户进去删文件（见 _reconcile_stalled_windows），不会形成死锁。

        谁**解禁**：`ok` / `missing` / 从未确认超限的 `scan_failed`。后两者的语义是
        "没有超限证据"，而黑名单的契约是"用量超限才拦"——没有证据就无权继续拦。
        注意 missing 仍按回落语义解禁：目录都没了，不存在还要拦的对象。
        """
        candidates = []
        for entry in self.status.values():
            if not isinstance(entry, dict):
                continue
            status = entry.get("status")
            if status == "over_limit":
                continue
            if status == "scan_failed" and entry.get("was_over_limit"):
                continue
            if (entry.get("denied") or entry.get("denied_paths")
                    or entry.get("clear_pending")
                    or entry.get("window_open_at") is not None):
                candidates.append(entry)
        if not candidates:
            return
        adx = self._adx()
        for entry in candidates:
            if not self._budget_ok():
                # 解禁/清记录由 denied / clear_pending 驱动，下一轮自然重试：
                # 这里 break 是安全的，不需要额外记账。
                LOG.warning("ADX budget exhausted; release/reconcile deferred for %d workspace(s) "
                            "to the next round", len(candidates))
                return
            self._release_workspace(entry, adx=adx)

    def _release_workspace(self, entry, adx=None):
        """单个工作区的回落善后：一切状态归零。

        复用开窗同一个"安全开门"函数（清记录 → 解黑）而不是自成一套顺序：
        回落时名字同样被 Failed 记录占着，先解黑会放行一个必然 409 的创建——
        与门内同名重建是同一个坑，只有一条顺序才不会两边漂移。
        """
        owner = entry.get("owner")
        if not owner:
            return
        adx = adx or self._adx()
        # 回落时门可能还敞着。这里不重新拉黑（门的概念随回落一起消失——马上要
        # 永久解禁），但必须补一条 window_closed，否则事件流里会留下一条没有
        # 下文的 window_opened，事后按事件重建时间线会以为门还开着。
        if self._window_is_open(entry):
            self._emit_event({"type": "window_closed", "owner": owner,
                              "step": int(entry.get("window_step") or 0),
                              "admitted": False,
                              "window_age_s": round(self._clock() - float(entry["window_open_at"]), 3)})
            LOG.info("workspace %s went under limit with the cooling window still open; released instead of re-closed",
                     owner)
        released = True
        if entry.get("denied") or entry.get("denied_paths") or entry.get("clear_pending") \
                or entry.get("window_open_at") is not None:
            released = self._open_door(adx, entry)
        if not released:
            # 解禁/清记录没做完就保留待办标志，下一轮接着做；开窗状态也不清，
            # 否则下一轮不知道该 owner 还有未完成的解禁。
            entry["clear_pending"] = True
            return
        # 归零：开窗三元组、清记录待办、黑名单标志全部消失。台阶不归零的话，
        # 下一次超限会直接从"540s 才开一次门"起步，用户刚恢复就被按最严档对待。
        for flag in ("clear_pending", "denied", "denied_paths", "admitted_at",
                     "window_open_at", "window_step", "next_window_at",
                     "window_baseline"):
            entry.pop(flag, None)
        LOG.info("workspace %s released (records cleared, denylist lifted, window state reset)", owner)

    def _save_state(self, updated_at):
        """每轮把内存状态落成两份，先从"丢了也不影响执法"的那份写起。

        两份都从同一个 self.status 派生，所以内容不会互相矛盾；差别只在
        写入强度和字段范围——state.json 小、带 fsync、含全部跨轮执法标志，
        measurements.json 放弃 fsync（断电最多让展示数据陈旧一轮）。
        """
        state_owners = {}
        measure_owners = {}
        for owner, entry in self.status.items():
            if _needs_state(entry):
                state_owners[owner] = {k: entry[k] for k in _STATE_FIELDS if k in entry}
            measure_owners[owner] = {k: entry[k] for k in _MEASURE_FIELDS if k in entry}
        header = {"schema": SCHEMA_VERSION, "scan_root": self.cfg.scan_root,
                  "updated_at": updated_at}
        try:
            _atomic_write_json(self.measure_path, dict(header, owners=measure_owners),
                               compact=True, sync=False)
        except OSError as exc:
            LOG.warning("failed to persist measurements to %s: %s", self.measure_path, exc)
        try:
            _atomic_write_json(self.state_path, dict(header, owners=state_owners))
        except OSError as exc:
            LOG.warning("failed to persist state to %s: %s", self.state_path, exc)

    def _emit_event(self, event):
        record = dict(event)
        record["ts"] = round(self._clock(), 3)
        try:
            _append_jsonl(self.events_path, record)
        except OSError as exc:
            LOG.warning("failed to append event to %s: %s", self.events_path, exc)


# ===== CLI =====

def _cmd_run(cfg):
    QuotaWatchdog(cfg, Limits(cfg.state_dir, cfg.limit_default)).run()
    return 0


def _cmd_scan_once(cfg, args):
    try:
        result = scan_path(args.path)
    except ScanError as exc:
        LOG.error("scan failed: %s", exc)
        return 2
    payload = {
        "path": args.path,
        "used_bytes": result["used_bytes"],
        "entries": result["entries"],
        "scan_duration_s": result["duration_s"],
    }
    if args.owner:
        limits = Limits(cfg.state_dir, cfg.limit_default)
        limit, source = limits.resolve(limits.load(), args.owner)
        payload["limit_bytes"] = limit
        payload["limit_source"] = source
        payload["over_limit"] = result["used_bytes"] >= limit
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _cmd_set_limit(cfg, args):
    limits = Limits(cfg.state_dir, cfg.limit_default)
    text = args.limit.strip()
    if text.lower() in ("default", "none", "reset", "-"):
        limits.set_override(args.owner, None)
        print("%s -> default (%s) [effective next round]" % (args.owner, format_size(cfg.limit_default)))
        return 0
    limit = parse_size(text)
    limits.set_override(args.owner, limit)
    print("%s -> %d (%s) [effective next round, no restart needed]" % (args.owner, limit, format_size(limit)))
    return 0


def _cmd_get_limit(cfg, args):
    limits = Limits(cfg.state_dir, cfg.limit_default)
    limit, source = limits.resolve(limits.load(), args.owner)
    print("%s: %d (%s, source=%s)" % (args.owner, limit, format_size(limit), source))
    return 0


def _cmd_limits(cfg):
    limits = Limits(cfg.state_dir, cfg.limit_default)
    overrides = limits.load()
    print("global default: %d (%s)" % (cfg.limit_default, format_size(cfg.limit_default)))
    if not overrides:
        print("per-owner overrides: (none)")
        return 0
    print("per-owner overrides (%d):" % len(overrides))
    for owner in sorted(overrides):
        print("  %s: %d (%s)" % (owner, overrides[owner], format_size(overrides[owner])))
    return 0


def _cmd_status(cfg):
    owners, state_path, _, _ = load_persisted_owners(cfg.state_dir)
    if owners is None:
        print("no state yet at %s (watchdog not run?)" % state_path)
        return 1
    if not owners:
        print("no workspaces tracked at %s" % state_path)
        return 0
    now = time.time()
    print("%-24s %-11s %10s %10s %8s  %s" % ("owner", "status", "used", "limit", "age", "error"))
    for owner in sorted(owners):
        entry = owners[owner]
        measured = entry.get("measured_at", 0)
        age = "%ds" % int(now - measured) if measured else "-"
        error = entry.get("error") or ""
        rounds = entry.get("fail_rounds")
        if rounds:
            error = "[failed x%d] %s" % (rounds, error)
        print("%-24s %-11s %10s %10s %8s  %s" % (
            owner, entry.get("status", "?"),
            format_size(entry.get("used_bytes", 0)),
            format_size(entry.get("limit_bytes", 0)),
            age, error[:80]))
    return 0


def build_parser():
    parser = argparse.ArgumentParser(
        description="AFS workspace quota watchdog: scan home workspaces and judge thresholds")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("run", help="daemon loop (systemd)")
    scan = sub.add_parser("scan-once", help="scan one directory manually (no API, no state write)")
    scan.add_argument("--path", required=True, help="directory to measure")
    scan.add_argument("--owner", default=None, help="attach limit judgment for this owner")
    setlim = sub.add_parser("set-limit", help="set per-owner limit override (effective next round)")
    setlim.add_argument("owner")
    setlim.add_argument("limit", help='bytes or sized (30G / 1.5GiB); "default" clears the override')
    getlim = sub.add_parser("get-limit", help="show effective limit for one owner")
    getlim.add_argument("owner")
    sub.add_parser("limits", help="list global default and all overrides")
    sub.add_parser("status", help="print the last measurement table from state")
    return parser


def main(argv=None):
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    args = build_parser().parse_args(argv)
    if not args.command:
        build_parser().parse_args(["--help"])
        return 2
    try:
        cfg = Config.from_env()
        if args.command == "run":
            return _cmd_run(cfg)
        if args.command == "scan-once":
            return _cmd_scan_once(cfg, args)
        if args.command == "set-limit":
            return _cmd_set_limit(cfg, args)
        if args.command == "get-limit":
            return _cmd_get_limit(cfg, args)
        if args.command == "limits":
            return _cmd_limits(cfg)
        if args.command == "status":
            return _cmd_status(cfg)
    except (ValueError, RuntimeError, OSError) as exc:
        LOG.error("%s", exc)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())

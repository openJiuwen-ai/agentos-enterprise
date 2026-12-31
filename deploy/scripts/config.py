# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""AgentOS 集群配置解析与角色推导工具。

读取 ~/.agentos/deploy/config.yaml，提供：
- 本机 IP 获取
- 角色推导（is_etcd_node / is_master_node）
- etcd initial-cluster 字符串生成

供 generate-systemd-units.py 和 agentos.sh 调用。
"""
import sys
import json
import ipaddress
import socket
import subprocess
import argparse
import importlib.util
import logging
import os
import tempfile
from pathlib import Path

DEFAULT_CONFIG_PATH = Path.home() / ".agentos" / "deploy" / "config.yaml"
ETCD_PEER_PORT = 32380
ETCD_CLIENT_PORT = 32379

# CLI 结果走 stdout（pure message format，agentos.sh 用 $(...) 取值不受影响）；
# 诊断信息走 stderr，不污染结果输出。
_LOGGER = logging.getLogger("agentos.config")
_stdout_h = logging.StreamHandler(sys.stdout)
_stdout_h.setLevel(logging.INFO)
_stdout_h.setFormatter(logging.Formatter("%(message)s"))
_stderr_h = logging.StreamHandler(sys.stderr)
_stderr_h.setLevel(logging.WARNING)
_stderr_h.setFormatter(logging.Formatter("[%(levelname)s] %(message)s"))
_LOGGER.addHandler(_stdout_h)
_LOGGER.addHandler(_stderr_h)
_LOGGER.setLevel(logging.INFO)
_LOGGER.propagate = False

# 通配 IP：本机真实 IP 不在列表时按这些兜底匹配（单机调试默认 config 场景）
WILDCARD_IPS = ("127.0.0.1", "0.0.0.0")


def _strip_quotes(s: str) -> str:
    s = s.strip()
    if len(s) >= 2 and (s[0] == s[-1] == '"' or s[0] == s[-1] == "'"):
        return s[1:-1]
    return s


def _parse_flow_list(val: str) -> list | None:
    """解析流式列表值：[] / ["a", "b"] / [a, b]；非列表形态返回 None。

    按逗号切分，不支持元素内含逗号（需要时请用块状列表写法）——
    config.yaml 的列表用途（IP:port / IP）不会出现逗号。
    """
    v = val.strip()
    if not (v.startswith("[") and v.endswith("]")):
        return None
    inner = v[1:-1].strip()
    if not inner:
        return []
    items = []
    for part in inner.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"Invalid flow list item (empty): {val}")
        items.append(_strip_quotes(part))
    return items


def _strip_inline_comment(raw: str) -> str:
    """去掉非引号包裹的行尾 # 注释（兼容紧邻引号后的 #comment）。"""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(raw):
        if escaped:
            escaped = False
            continue
        if in_double and ch == "\\":
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if idx == 0 or raw[idx - 1] in (" ", "\t", '"', "'"):
                return raw[:idx].rstrip()
    return raw.rstrip()


def _parse_scalar_value(val: str):
    """按 YAML 基本标量语义解析未引号化的 null/~、flow dict 与引号字符串。"""
    v = val.strip()
    if v in ("null", "~"):
        return None
    if v == "{}":
        return {}
    if v.startswith("{") and v.endswith("}"):
        return _parse_flow_dict(v)
    return _strip_quotes(v)


def _parse_flow_dict(val: str) -> dict:
    """解析单层或简单嵌套流式映射：{k: v, ...}。"""
    inner = val[1:-1].strip()
    if not inner:
        return {}
    result = {}
    parts = []
    depth = 0
    in_single = False
    in_double = False
    start = 0
    for idx, ch in enumerate(inner):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double:
            if ch in "{[":
                depth += 1
            elif ch in "}]":
                depth -= 1
            elif ch == "," and depth == 0:
                parts.append(inner[start:idx].strip())
                start = idx + 1
    tail = inner[start:].strip()
    if tail:
        parts.append(tail)
    for part in parts:
        if ":" not in part:
            raise ValueError(f"Invalid flow mapping entry: {part}")
        k, _, v = part.partition(":")
        k = _strip_quotes(k)
        v = v.strip()
        flow_list = _parse_flow_list(v)
        if flow_list is not None:
            result[k] = flow_list
        elif v:
            result[k] = _parse_scalar_value(v)
        else:
            result[k] = None
    return result


def _parse_yaml_v2(text: str) -> dict | None:
    """两阶段 YAML 解析器：先 token 化，再组装。

    支持 config.yaml 用到的语法：dict（块状与流式）、list（块状与流式）、scalar/null、注释。
    """
    tokens = []
    for raw in text.splitlines():
        stripped = raw.strip()
        # 整行注释
        if stripped.startswith("#"):
            continue
        # 去掉非引号内的行尾注释
        line = _strip_inline_comment(raw)
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        content = line.strip()
        if content.startswith("- "):
            tokens.append((indent, "list_item", content[2:].strip()))
        elif content == "-":
            tokens.append((indent, "list_item", ""))
        else:
            tokens.append((indent, "kv", content))
    if not tokens:
        return None

    def parse_block(start: int, parent_indent: int):
        obj = {}
        items = []
        i = start
        seen_kv = False
        seen_list = False
        while i < len(tokens):
            indent, kind, payload = tokens[i]
            if indent <= parent_indent:
                break
            if kind == "list_item":
                if seen_kv:
                    raise ValueError("Mixing list and dict at same level")
                seen_list = True
                items.append(_strip_quotes(payload))
                i += 1
            else:
                if seen_list:
                    raise ValueError("Mixing list and dict at same level")
                seen_kv = True
                if ":" not in payload:
                    raise ValueError(f"Invalid line (no key:value): {payload}")
                key, _, val = payload.partition(":")
                key = key.strip()
                val = val.strip()
                if val:
                    flow = _parse_flow_list(val)
                    if flow is not None:
                        obj[key] = flow
                    else:
                        obj[key] = _parse_scalar_value(val)
                    i += 1
                else:
                    if i + 1 < len(tokens) and tokens[i + 1][0] > indent:
                        sub, i = parse_block(i + 1, indent)
                        obj[key] = sub
                    elif i + 1 < len(tokens) and tokens[i + 1][:2] == (indent, "list_item"):
                        # PyYAML's default output places sequence dashes at the
                        # mapping key's indentation (e.g. cluster_nodes:\n- IP).
                        sequence = []
                        i += 1
                        while i < len(tokens) and tokens[i][:2] == (indent, "list_item"):
                            sequence.append(_strip_quotes(tokens[i][2]))
                            i += 1
                        obj[key] = sequence
                    else:
                        obj[key] = {}
                        i += 1
        if seen_list:
            return items, i
        return obj, i

    result, _ = parse_block(0, -1)
    if isinstance(result, list):
        raise ValueError("Top-level YAML cannot be a list")
    return result


def load_full_config(config_path: Path = DEFAULT_CONFIG_PATH) -> dict:
    """加载 config.yaml，返回完整顶层配置字典（cluster 及其余顶层字段）。

    优先用 PyYAML，未安装时回退到内联简单解析器（两者对 config.yaml 用到的
    dict/块状与流式 list/scalar/注释语法解析结果一致；内联解析器的流式列表
    不支持元素内含逗号，该场景请用块状写法）。
    """
    if not config_path.exists():
        raise FileNotFoundError(f"Config file not found: {config_path}")
    with open(config_path, "r", encoding="utf-8") as f:
        text = f.read()
    try:
        import yaml
        data = yaml.safe_load(text)
    except ImportError:
        data = _parse_yaml_v2(text)
    if not isinstance(data, dict):
        raise ValueError(f"Invalid config: top level must be a mapping in {config_path}")
    return data


def load_config(config_path: Path = DEFAULT_CONFIG_PATH) -> dict:
    """加载 config.yaml，校验并返回 cluster 配置字典。"""
    data = load_full_config(config_path)
    cluster = data.get("cluster")
    if not cluster or not isinstance(cluster, dict):
        raise ValueError(f"Invalid config: missing 'cluster' section in {config_path}")
    for field in ("etcd_nodes", "master_nodes", "ingress_virtual_ip"):
        if field not in cluster:
            raise ValueError(f"Invalid config: missing 'cluster.{field}' in {config_path}")
    if not isinstance(cluster["etcd_nodes"], list) or not cluster["etcd_nodes"]:
        raise ValueError("Invalid config: 'cluster.etcd_nodes' must be a non-empty list")
    if not isinstance(cluster["master_nodes"], list) or not cluster["master_nodes"]:
        raise ValueError("Invalid config: 'cluster.master_nodes' must be a non-empty list")
    # cluster_nodes 为可选字段：存在则必须是 non-empty list；缺失时不报错，
    # 以免破坏读取尚未更新的持久化 config.yaml 的其它调用方（如 autofs_program_map.sh）。
    if "cluster_nodes" in cluster:
        if not isinstance(cluster["cluster_nodes"], list) or not cluster["cluster_nodes"]:
            raise ValueError("Invalid config: 'cluster.cluster_nodes' must be a non-empty list when present")
    return cluster


def load_trace_endpoints(config_path: Path = DEFAULT_CONFIG_PATH) -> list:
    """读取顶层 trace_otlp_endpoints（collector OTLP gRPC 地址列表，主备语义）。

    - 缺省 / 空列表 / 空值 ⇒ 返回 []（tracing 关闭）
    - 必须为非空字符串列表；host:port 格式校验由部署脚本完成
    - AgentRuntime（ADX）只支持 OTLP/HTTP，渲染 ADX 部署配置时 4317 会映射为 4318
    """
    data = load_full_config(config_path)
    endpoints = data.get("trace_otlp_endpoints", [])
    if endpoints is None:
        endpoints = []
    if not isinstance(endpoints, list) or not all(
        isinstance(e, str) and e.strip() for e in endpoints
    ):
        raise ValueError("Invalid config: 'trace_otlp_endpoints' must be a list of non-empty strings")
    return [e.strip() for e in endpoints]


def load_security_config(config_path: Path = DEFAULT_CONFIG_PATH) -> dict:
    """读取顶层 security 段（请求认证 / 证书配置）。

    security.certificate_path 是请求认证（严格模式）的总开关：
      - 非空：开启，agentos.sh check/init/up 校验并准备证书；证书材料位于
        certificate_path 指定的 /run 明文目录（Platform 集成部署由
        platform-security-materialize 物化到 /run/mindagent-platform-tls；
        独立部署由运维/外部机制提供）：
        ca.crt + public/internal/common/{server.crt,server.key}（明文 key）。
      - 空或缺省：关闭（仅开发/隔离/受控维护窗口使用）。
    """
    data = load_full_config(config_path)
    section = data.get("security")
    if section is None:
        section = {}
    if not isinstance(section, dict):
        raise ValueError(f"Invalid config: 'security' must be a mapping in {config_path}")
    certificate_path = section.get("certificate_path", "")
    # 空值归一：PyYAML 对裸键返回 None；内联解析器对裸键返回 {}。
    # 两者都表示"未配置/关闭"，不能因解析器差异报 must be a string。
    if certificate_path is None or certificate_path == {}:
        certificate_path = ""
    if not isinstance(certificate_path, str):
        raise ValueError("Invalid config: 'security.certificate_path' must be a string")
    return {"certificate_path": certificate_path.strip()}


def load_agent_memory_config(config_path: Path = DEFAULT_CONFIG_PATH) -> dict:
    """读取顶层 agent_memory 段（共享 Agent Memory HTTP 服务配置）。

    - 缺省或 remote_url 为空 ⇒ 返回 {"remote_url": ""}（关闭，不修改 Swarm 记忆配置）；
    - 非空 remote_url 按企业版安全契约校验（非回环地址必须 https://，禁止内嵌凭据/query/fragment）。
    """
    data = load_full_config(config_path)
    section = data.get("agent_memory")
    if section is None:
        section = {}
    if not isinstance(section, dict):
        raise ValueError(f"Invalid config: 'agent_memory' must be a mapping in {config_path}")
    remote_url = section.get("remote_url", "")
    if remote_url is None or remote_url == {}:
        remote_url = ""
    if not isinstance(remote_url, str):
        raise ValueError("Invalid config: 'agent_memory.remote_url' must be a string")
    helper_path = Path(__file__).resolve().with_name("agentos_memory.py")
    spec = importlib.util.spec_from_file_location("agentos_memory_helper", helper_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Cannot load agentos_memory helper from {helper_path}")
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    return {"remote_url": helper.normalize_remote_url(remote_url)}


def get_local_ip() -> str:
    """获取本机 IP（与 agentos.sh 角色推导用的 IP 对齐）。

    优先级：UDP socket 连接获取本机出口 IP > hostname -I > 127.0.0.1

    每一级探测都是"尽力而为"：失败则降级到下一级，最终回 127.0.0.1。
    降级时把原因记到 stderr，便于排查网络环境问题，但不抛异常。
    """
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        if ip and not ip.startswith("127."):
            return ip
    except OSError as e:
        _LOGGER.warning("get_local_ip UDP probe failed: %s", e)
    try:
        ips = socket.gethostbyname(socket.gethostname())
        if ips and not ips.startswith("127."):
            return ips.split()[0]
    except OSError as e:
        _LOGGER.warning("get_local_ip hostname lookup failed: %s", e)
    return "127.0.0.1"


def _routed_node_ip(cluster: dict, candidates: set[str]) -> str:
    """Find a local source address on a route to a configured control node."""
    peers = dict.fromkeys([*cluster["master_nodes"], *cluster["etcd_nodes"]])
    for peer in peers:
        try:
            route = subprocess.run(["ip", "-4", "route", "get", str(peer)],
                                   capture_output=True, text=True, check=False)
            fields = route.stdout.split() if route.returncode == 0 else []
            source = fields[fields.index("src") + 1] if "src" in fields else ""
        except (OSError, IndexError):
            continue
        if source in candidates:
            return source
    return ""


def select_adx_node_ip(cluster: dict, local_ips: str, requested_ip: str = "") -> str:
    """Select a local node address, using control-node routes for legacy inventories."""
    local = set()
    for value in local_ips.split():
        try:
            local.add(str(ipaddress.IPv4Address(value)))
        except ipaddress.AddressValueError:
            continue
    nodes = cluster.get("cluster_nodes")
    if nodes is None:
        # Master/etcd lists identify route destinations, not all worker addresses.
        usable = {value for value in local
                  if not ipaddress.IPv4Address(value).is_loopback
                  and not ipaddress.IPv4Address(value).is_unspecified}
        if requested_ip:
            requested = str(ipaddress.IPv4Address(requested_ip))
            if requested not in usable:
                raise ValueError(f"Requested node IP {requested} is not a local non-loopback interface address")
            return requested
        control_matches = usable.intersection([*cluster["master_nodes"], *cluster["etcd_nodes"]])
        if len(control_matches) == 1:
            return next(iter(control_matches))
        source = _routed_node_ip(cluster, control_matches or usable)
        if source:
            return source
        if control_matches:
            raise ValueError("Multiple configured node IPs are local: " + ", ".join(sorted(control_matches))
                             + "; specify --ip to select this node")
        raise ValueError("No Master/etcd route selects a local non-loopback node IP; "
                         "check peer routes or specify --ip")
    configured = set()
    for value in nodes:
        if value == "localhost":
            value = "127.0.0.1"
        configured.add(str(ipaddress.IPv4Address(value)))
    candidates = {value for value in configured
                  if not ipaddress.IPv4Address(value).is_loopback
                  and not ipaddress.IPv4Address(value).is_unspecified}
    if not candidates:
        raise ValueError("Configure a non-loopback node IP in cluster.cluster_nodes "
                         "(or master_nodes/etcd_nodes for legacy inventories)")
    if requested_ip:
        requested = str(ipaddress.IPv4Address(requested_ip))
        if requested not in candidates:
            raise ValueError(f"Requested node IP {requested} is not a configured non-loopback node address")
        if requested not in local:
            raise ValueError(f"Requested node IP {requested} is not a local interface address")
        return requested
    matches = sorted(candidates & local)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        # Routing only chooses among configured, locally owned addresses.
        source = _routed_node_ip(cluster, set(matches))
        if source:
            return source
        raise ValueError("Multiple configured node IPs are local: " + ", ".join(matches)
                         + "; specify --ip to select this node")
    raise ValueError("No configured node IP matches a local interface; check cluster.cluster_nodes and --ip")


def _write_config_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".config-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), mode)
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _loopback_inventory(cluster: dict) -> bool:
    addresses = [value for key in ("cluster_nodes", "master_nodes", "etcd_nodes")
                 for value in cluster.get(key, [])]
    return bool(addresses) and all(
        ipaddress.IPv4Address("127.0.0.1" if value == "localhost" else value).is_loopback
        for value in addresses)


def select_deploy_config(source: Path, destination: Path) -> Path:
    """Return the config file init/up would consume, without modifying the system.

    This mirrors the selection rules of prepare_deploy_config so read-only callers
    (agentos.sh check) validate exactly the inventory a later init/up will use.
    """
    source, destination = source.resolve(), destination.resolve()
    if source == destination or not source.exists():
        return destination
    if not destination.exists():
        return source
    incoming = source.read_text(encoding="utf-8")
    current = destination.read_text(encoding="utf-8")
    if incoming == current:
        return destination
    baseline = destination.with_name(".config.yaml.last-sync")
    if baseline.exists():
        previous = baseline.read_text(encoding="utf-8")
        if current == previous:
            return source
        if incoming != previous:
            raise ValueError(f"Deployment configs changed on both sides: {source} and {destination}; "
                             "reconcile these files before init/up/restart")
        return destination
    if _loopback_inventory(load_config(destination)):
        return source
    if not _loopback_inventory(load_config(source)):
        raise ValueError(f"Deployment configs differ without an install baseline: {source} and {destination}; "
                         "reconcile these files before init/up/restart")
    return destination


def prepare_deploy_config(source: Path, destination: Path, local_ips: str, requested_ip: str = "") -> str:
    """Reconcile edits since install before any service consumes the inventory."""
    source, destination = source.resolve(), destination.resolve()
    baseline = destination.with_name(".config.yaml.last-sync")
    if source == destination or not source.exists():
        return select_adx_node_ip(load_config(destination), local_ips, requested_ip)
    selected = select_deploy_config(source, destination)
    node_ip = select_adx_node_ip(load_config(selected), local_ips, requested_ip)
    content = selected.read_text(encoding="utf-8")
    peer = destination if selected == source else source
    if not peer.exists() or peer.read_text(encoding="utf-8") != content:
        _write_config_atomic(peer, content)
        print(f"Deployment config synchronized: {selected} -> {peer}", file=sys.stderr)
    if not baseline.exists() or baseline.read_text(encoding="utf-8") != content:
        _write_config_atomic(baseline, content)
    return node_ip


def find_ip_index(ip: str, ip_list: list) -> int:
    """返回 ip 在 ip_list 中的索引，未找到返回 -1。"""
    for i, node_ip in enumerate(ip_list):
        if node_ip == ip:
            return i
    return -1


def find_local_match_index(local_ip: str, ip_list: list) -> int:
    """返回本机在 ip_list 中的匹配索引，未找到返回 -1。

    匹配优先级：真实本机 IP > 通配 IP（127.0.0.1 / 0.0.0.0）。
    通配 IP 视为本机匹配，用于单机调试默认 config 场景。
    """
    idx = find_ip_index(local_ip, ip_list)
    if idx >= 0:
        return idx
    for wildcard in WILDCARD_IPS:
        idx = find_ip_index(wildcard, ip_list)
        if idx >= 0:
            return idx
    return -1


def is_etcd_node(local_ip: str, cluster: dict) -> bool:
    return find_local_match_index(local_ip, cluster["etcd_nodes"]) >= 0


def is_single_node(cluster: dict) -> bool:
    nodes = cluster.get("cluster_nodes")
    if nodes is not None:
        if len(nodes) == 1 and len(cluster["master_nodes"]) != 1:
            raise ValueError("single-node cluster requires exactly one master node")
        return len(nodes) == 1
    # Older configurations omit the full inventory. Only the local wildcard
    # is unambiguous because a multi-node cluster can have one master.
    return len(cluster["master_nodes"]) == 1 and cluster["master_nodes"][0] in (*WILDCARD_IPS, "localhost")


def is_master_node(local_ip: str, cluster: dict) -> bool:
    return is_single_node(cluster) or find_local_match_index(local_ip, cluster["master_nodes"]) >= 0


def etcd_node_name(index: int) -> str:
    """etcd 节点名：etcd0, etcd1, ..."""
    return f"etcd{index}"


def build_initial_cluster(etcd_nodes: list) -> str:
    """生成 etcd --initial-cluster 参数值。

    格式：etcd0=http://IP0:32380,etcd1=http://IP1:32380,...
    """
    parts = []
    for i, ip in enumerate(etcd_nodes):
        parts.append(f"{etcd_node_name(i)}=http://{ip}:{ETCD_PEER_PORT}")
    return ",".join(parts)


def get_coordinator_ip(cluster: dict) -> str:
    """返回 master_nodes[0]，Worker 引导连接使用。"""
    return cluster["master_nodes"][0]


def get_etcd_advertise_ip(local_ip: str, cluster: dict) -> str:
    """返回本机 etcd advertise IP（etcd_nodes 中匹配到的 config IP）。

    通配匹配时返回通配 IP 本身（如 127.0.0.1），不能返回 get_local_ip 的真实 IP，
    否则 advertise 地址与 initial-cluster 不一致导致 etcd bootstrap 失败。
    """
    idx = find_local_match_index(local_ip, cluster["etcd_nodes"])
    if idx < 0:
        raise ValueError(f"local IP {local_ip} not in etcd_nodes")
    return cluster["etcd_nodes"][idx]


def main():
    parser = argparse.ArgumentParser(description="AgentOS config parser and role derivation")
    parser.add_argument(
        "--config",
        type=str,
        default=str(DEFAULT_CONFIG_PATH),
        help=f"Config file path (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--ip",
        type=str,
        default="",
        help="Override local IP detection (for multi-NIC environments)",
    )
    parser.add_argument("--local-ips", default="", help="Local interface addresses for ADX node selection")
    sub = parser.add_subparsers(dest="cmd", required=True)
    prepare = sub.add_parser("prepare", help="Reconcile deployment configs and validate this node before startup")
    prepare.add_argument("--destination", type=Path, default=DEFAULT_CONFIG_PATH)
    effective = sub.add_parser(
        "effective-config",
        help="Print the config file init/up would consume, without modifying any file",
    )
    effective.add_argument("--destination", type=Path, default=DEFAULT_CONFIG_PATH)
    sub.add_parser(
        "security-certificate-path",
        help="Print security.certificate_path (empty means request authentication is disabled)",
    )
    sub.add_parser(
        "agent-memory-url",
        help="Print validated agent_memory.remote_url (empty means shared memory wiring is disabled)",
    )
    sub.add_parser("adx-node-ip", help="Select a configured node IP from local interfaces")
    sub.add_parser("local-ip", help="Print local IP")
    sub.add_parser("is-etcd-node", help="Exit 0 if local IP is in etcd_nodes")
    sub.add_parser("is-master-node", help="Exit 0 if local IP is in master_nodes")
    sub.add_parser("swarm-role", help="Print worker, master or mixed-master for Gateway placement")
    sub.add_parser("etcd-name", help="Print etcd node name for this host")
    sub.add_parser("initial-cluster", help="Print etcd --initial-cluster value")
    sub.add_parser("coordinator-ip", help="Print master_nodes[0]")
    sub.add_parser("single-node", help="Print 1 for single-node topology or 0 otherwise")
    sub.add_parser("master-nodes", help="Print all master node IPs, space-separated")
    sub.add_parser("etcd-advertise-ip", help="Print this host's etcd advertise IP")
    sub.add_parser("etcd-nodes", help="Print all etcd node IPs, space-separated")
    sub.add_parser("cluster-nodes", help="Print all cluster node IPs (cluster_nodes), space-separated")
    sub.add_parser("ingress-vip", help="Print ingress_virtual_ip")
    sub.add_parser(
        "trace-endpoints",
        help="Print trace_otlp_endpoints, space-separated (empty line when tracing is off)",
    )
    sub.add_parser("all", help="Print all derived values as JSON")

    args = parser.parse_args()
    if args.cmd == "prepare":
        _LOGGER.info(prepare_deploy_config(Path(args.config), args.destination, args.local_ips, args.ip))
        return
    if args.cmd == "effective-config":
        _LOGGER.info(str(select_deploy_config(Path(args.config), args.destination)))
        return
    if args.cmd == "security-certificate-path":
        _LOGGER.info(load_security_config(Path(args.config))["certificate_path"])
        return
    if args.cmd == "agent-memory-url":
        _LOGGER.info(load_agent_memory_config(Path(args.config))["remote_url"])
        return
    cluster = load_config(Path(args.config))
    if args.cmd == "adx-node-ip":
        _LOGGER.info(select_adx_node_ip(cluster, args.local_ips, args.ip))
        return
    local_ip = args.ip if args.ip else get_local_ip()

    if args.cmd == "local-ip":
        _LOGGER.info(local_ip)
        return
    if args.cmd == "is-etcd-node":
        sys.exit(0 if is_etcd_node(local_ip, cluster) else 1)
    if args.cmd == "is-master-node":
        sys.exit(0 if is_master_node(local_ip, cluster) else 1)
    if args.cmd == "swarm-role":
        masters = set(cluster["master_nodes"])
        workers = set(cluster.get("cluster_nodes", [])) - masters
        if not is_master_node(local_ip, cluster):
            _LOGGER.info("worker")
        elif len(masters) > 1 and workers:
            _LOGGER.info("mixed-master")
        else:
            _LOGGER.info("master")
        return
    if args.cmd == "etcd-name":
        idx = find_local_match_index(local_ip, cluster["etcd_nodes"])
        if idx < 0:
            _LOGGER.error("local IP %s not in etcd_nodes", local_ip)
            sys.exit(1)
        _LOGGER.info(etcd_node_name(idx))
        return
    if args.cmd == "initial-cluster":
        _LOGGER.info(build_initial_cluster(cluster["etcd_nodes"]))
        return
    if args.cmd == "coordinator-ip":
        _LOGGER.info(get_coordinator_ip(cluster))
        return
    if args.cmd == "single-node":
        _LOGGER.info("1" if is_single_node(cluster) else "0")
        return
    if args.cmd == "master-nodes":
        _LOGGER.info(" ".join(cluster["master_nodes"]))
        return
    if args.cmd == "etcd-advertise-ip":
        _LOGGER.info(get_etcd_advertise_ip(local_ip, cluster))
        return
    if args.cmd == "etcd-nodes":
        _LOGGER.info(" ".join(cluster["etcd_nodes"]))
        return
    if args.cmd == "cluster-nodes":
        nodes = cluster.get("cluster_nodes")
        if not nodes:
            _LOGGER.error("cluster.cluster_nodes is missing or empty in %s", args.config)
            sys.exit(1)
        _LOGGER.info(" ".join(nodes))
        return
    if args.cmd == "ingress-vip":
        _LOGGER.info(cluster["ingress_virtual_ip"])
        return
    if args.cmd == "trace-endpoints":
        _LOGGER.info(" ".join(load_trace_endpoints(Path(args.config))))
        return
    if args.cmd == "all":
        etcd_idx = find_local_match_index(local_ip, cluster["etcd_nodes"])
        result = {
            "local_ip": local_ip,
            "is_etcd_node": is_etcd_node(local_ip, cluster),
            "is_master_node": is_master_node(local_ip, cluster),
            "etcd_name": etcd_node_name(etcd_idx) if etcd_idx >= 0 else None,
            "etcd_index": etcd_idx,
            "initial_cluster": build_initial_cluster(cluster["etcd_nodes"]),
            "coordinator_ip": get_coordinator_ip(cluster),
            "ingress_virtual_ip": cluster["ingress_virtual_ip"],
            "etcd_nodes": cluster["etcd_nodes"],
            "master_nodes": cluster["master_nodes"],
            "cluster_nodes": cluster.get("cluster_nodes", []),
        }
        _LOGGER.info(json.dumps(result, indent=2))
        return


if __name__ == "__main__":
    main()

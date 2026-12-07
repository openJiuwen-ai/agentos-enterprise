# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""监听地址选择方案单元测试：渲染结果不含 0.0.0.0、yaml 绑定值、源码关键行。

覆盖四项改动的配置级断言：
- coordinator.yaml / node.yaml listen 值不含 0.0.0.0
- port-matrix 绑定列描述不含 0.0.0.0
- etcd.sh / redis.sh 源码中双绑关键行存在且不含通配绑定

双绑生成逻辑的具体 IP 值由集成测试（多节点/单机环境 ss -ltn）覆盖，
不在单测中硬编码 IP 地址。
"""

import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

ETCD_SH = ROOT / "deploy/etcd.sh"
REDIS_SH = ROOT / "deploy/redis.sh"
COORDINATOR_YAML = ROOT / "deploy/agent-runtime/defaults/coordinator.yaml"
NODE_YAML = ROOT / "deploy/agent-runtime/defaults/node.yaml"
PORT_MATRIX_ZH = ROOT / "docs/zh/reference/port-matrix.md"
PORT_MATRIX_EN = ROOT / "docs/en/reference/port-matrix.md"


def _read(path):
    return path.read_text(encoding="utf-8")


# ===== 1. yaml 静态断言：listen/bind 不含 0.0.0.0 =====

class YamlBindingTests(unittest.TestCase):
    """coordinator.yaml 与 node.yaml 的 listen/bind 字段不含 0.0.0.0。"""

    def test_coordinator_yaml(self):
        content = _read(COORDINATOR_YAML)
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith("listen:"):
                self.assertNotIn("0.0.0.0", stripped, f"wildcard in: {stripped}")

    def test_node_yaml_listen_fields(self):
        content = _read(NODE_YAML)
        for line in content.splitlines():
            stripped = line.strip()
            if stripped.startswith("listen:") and "19091" not in stripped:
                # metrics_listen 是有意的回环，不算违规
                self.assertNotIn("0.0.0.0", stripped, f"wildcard in: {stripped}")

    def test_node_yaml_relay_bind(self):
        content = _read(NODE_YAML)
        for line in content.splitlines():
            stripped = line.strip()
            if "ADX_DATA_PLANE_RELAY_BIND" in stripped and "RELAY_ADVERTISE" not in stripped:
                self.assertNotIn("0.0.0.0", stripped, f"wildcard in: {stripped}")


# ===== 2. port-matrix 绑定列不含 0.0.0.0（方案变更端口） =====

class PortMatrixTests(unittest.TestCase):
    """port-matrix 中方案涉及的端口绑定列不含 0.0.0.0。"""

    CHANGED_ROWS = [
        "Coordinator API",
        "Node API",
        "Node Relay",
        "Runtime Control",
        "etcd client",
        "etcd peer",
        "Redis",
        "AFS",
    ]

    def _check_no_wildcard(self, path):
        content = _read(path)
        for line in content.splitlines():
            if any(name in line for name in self.CHANGED_ROWS) and "|" in line:
                parts = [p.strip() for p in line.split("|")]
                if len(parts) >= 4:
                    bind_column = parts[3]
                    self.assertNotIn(
                        "0.0.0.0", bind_column,
                        f"port-matrix wildcard in bind column: {line.strip()}",
                    )

    def test_port_matrix_zh(self):
        self._check_no_wildcard(PORT_MATRIX_ZH)

    def test_port_matrix_en(self):
        self._check_no_wildcard(PORT_MATRIX_EN)


# ===== 3. etcd.sh / redis.sh 源码级回归检查 =====

class SourceCodeRegressionTests(unittest.TestCase):
    """etcd.sh 与 redis.sh 源码中方案改动的关键行仍然存在，且不含通配绑定。"""

    def test_etcd_client_listen_dual_bind_exists(self):
        """etcd.sh 包含双绑构造逻辑（127 + advertise_ip 或本机地址）。"""
        content = _read(ETCD_SH)
        self.assertIn("client_listen", content, "dual-bind variable not found")
        self.assertIn("127.0.0.1", content, "loopback in client_listen not found")
        # 单机形态追加本机非回环地址
        self.assertIn("local-ip", content, "single-node local-ip fallback not found")

    def test_etcd_client_listen_no_wildcard_in_unit(self):
        """etcd.sh 生成的 unit 文件模板中 listen-client-urls 不含 0.0.0.0。"""
        content = _read(ETCD_SH)
        client_lines = [l for l in content.splitlines() if "listen-client-urls" in l]
        self.assertTrue(client_lines, "listen-client-urls not found")
        for line in client_lines:
            self.assertNotIn("0.0.0.0", line, f"wildcard in client: {line.strip()}")

    def test_etcd_peer_no_wildcard(self):
        """etcd.sh peer 口绑 advertise_ip（非 0.0.0.0）。"""
        content = _read(ETCD_SH)
        peer_lines = [l for l in content.splitlines() if "listen-peer-urls" in l]
        self.assertTrue(peer_lines, "listen-peer-urls not found")
        for line in peer_lines:
            self.assertNotIn("0.0.0.0", line, f"wildcard in peer: {line.strip()}")

    def test_redis_bind_addrs_exists(self):
        """redis.sh 包含 REDIS_BIND_ADDRS 双绑逻辑，且不含 bind 0.0.0.0。"""
        content = _read(REDIS_SH)
        self.assertIn("REDIS_BIND_ADDRS", content, "REDIS_BIND_ADDRS not found")
        self.assertNotIn("bind 0.0.0.0", content, "wildcard bind found in redis.sh")

    def test_redis_bind_addrs_loopback_fallback(self):
        """redis.sh 单机回退分支存在（master 为回环时单绑回环）。"""
        content = _read(REDIS_SH)
        self.assertIn("REDIS_BIND_ADDRS=\"127.0.0.1\"", content,
                      "loopback-only fallback not found in redis.sh")

    def test_redis_bind_addrs_dual_branch(self):
        """redis.sh 多节点双绑分支存在（回环 + 节点地址拼接）。"""
        content = _read(REDIS_SH)
        self.assertIn("127.0.0.1 ${node}", content,
                      "dual-bind branch not found in redis.sh")


if __name__ == "__main__":
    unittest.main()

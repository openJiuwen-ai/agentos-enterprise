"""原集群 peer 协议迁移的离线回归。"""
import importlib.util
import json
import struct
import subprocess
from ipaddress import IPv6Address
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[2] / 'deploy'

NODE_A = str(IPv6Address(0x20010DB8000000000000000000000001))
NODE_B = str(IPv6Address(0x20010DB8000000000000000000000002))
SPEC = importlib.util.spec_from_file_location('etcd_peer', DEPLOY / 'scripts/etcd_peer.py')
peer = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(peer)


def _extract_shell_function(name):
    text = (DEPLOY / 'etcd.sh').read_text()
    start = text.index(name + '() {')
    return text[start:text.index('\n}', start) + 2]


def _bolt_leaf_page(items, flags=0):
    count = len(items)
    elements = bytearray()
    payload = bytearray()
    for index, (key, value) in enumerate(items):
        element_offset = 16 + index * 16
        payload_offset = 16 + count * 16 + len(payload)
        elements.extend(struct.pack('<IIII', flags, payload_offset - element_offset, len(key), len(value)))
        payload.extend(key)
        payload.extend(value)
    return struct.pack('<QHHI', 0, 0x02, count, 0) + elements + payload


def _write_bolt_db(path, peer_urls):
    member_items = []
    for index, url in enumerate(peer_urls):
        value = json.dumps({'id': index + 1, 'peerURLs': url if isinstance(url, list) else [url]}).encode()
        member_items.append((f'members/{index:x}'.encode(), value))
    bucket = struct.pack('<QQ', 0, 0) + _bolt_leaf_page(member_items)
    root = _bolt_leaf_page([(b'members', bucket)], flags=0x01)
    pages = []
    for txid in (2, 1):
        meta = bytearray(4096)
        struct.pack_into('<QHHI', meta, 0, txid, 0x04, 0, 0)
        struct.pack_into('<IIII', meta, 16, 0xED0CDAED, 2, 4096, 0)
        struct.pack_into('<QQQQQ', meta, 32, 2, 0, 0, 3, txid)
        pages.append(bytes(meta))
    path.mkdir(parents=True, exist_ok=True)
    path.joinpath('db').write_bytes(b''.join(pages) + root.ljust(4096, b'\0'))


@pytest.mark.parametrize('marker,expected', [
    (None, 'unknown'), ('http', 'http'), ('https', 'https'), ('ftp', None), ('', None),
])
def test_marker(tmp_path, marker, expected):
    fn = _extract_shell_function('_etcd_data_peer_scheme')
    path = tmp_path / 'marker'
    if marker is not None:
        path.write_text(marker + '\n')
    result = subprocess.run(
        ['bash', '-c', 'error() { exit 1; }\n' + fn + '\n_etcd_data_peer_scheme "$1"', 'test', str(path)],
        capture_output=True, text=True,
    )
    assert (result.stdout.strip() if not result.returncode else None) == expected


@pytest.mark.parametrize('marker,detected,state,expected,ok', [
    ('http', 'https', False, 'http', True),
    ('https', 'http', False, 'https', True),
    ('unknown', 'http', False, 'http', True),
    ('unknown', 'https', False, 'https', True),
    ('unknown', None, False, None, False),
    ('unknown', None, True, 'unknown', True),
])
def test_resolve_data_peer_scheme(tmp_path, marker, detected, state, expected, ok):
    fn = _extract_shell_function('_etcd_resolve_data_peer_scheme')
    state_file = tmp_path / 'state'
    if state:
        state_file.write_text('{}\n')
    script = (
        'error() { exit 1; }\n' + fn + '\n'
        '_etcd_detect_data_peer_scheme() { [ -n "${DETECTED:-}" ] || return 1; printf "%s\\n" "${DETECTED}"; }\n'
        '_etcd_resolve_data_peer_scheme "$1" "$2"'
    )
    env = {'PATH': '/usr/bin:/bin', 'DETECTED': detected or ''}
    result = subprocess.run(
        ['bash', '-c', script, 'test', marker, str(state_file)],
        capture_output=True, text=True, env=env,
    )
    assert (result.returncode == 0) is ok
    assert (result.stdout.strip() if ok else None) == expected


@pytest.mark.parametrize('scheme', ['http', 'https'])
def test_detect_scheme_from_backend(tmp_path, scheme):
    data_dir = tmp_path / scheme
    (data_dir / 'member' / 'snap').mkdir(parents=True)
    _write_bolt_db(data_dir / 'member' / 'snap', [
        f'{scheme}://[{NODE_A}]:32380', f'{scheme}://[{NODE_B}]:32380',
    ])
    assert peer.detect_scheme(data_dir) == scheme


def test_detect_scheme_rejects_mixed_or_corrupt_backend(tmp_path):
    mixed = tmp_path / 'mixed'
    (mixed / 'member' / 'snap').mkdir(parents=True)
    _write_bolt_db(mixed / 'member' / 'snap', [
        f'http://[{NODE_A}]:32380', f'https://[{NODE_B}]:32380',
    ])
    with pytest.raises(ValueError, match='single'):
        peer.detect_scheme(mixed)
    corrupt = tmp_path / 'corrupt'
    (corrupt / 'member' / 'snap').mkdir(parents=True)
    (corrupt / 'member' / 'snap' / 'db').write_bytes(b'bad')
    with pytest.raises(ValueError):
        peer.detect_scheme(corrupt)


@pytest.mark.parametrize('stages,index,phase,action', [
    ([0], 0, 0, 'direct'), ([2], 0, 0, 'complete'),
    ([0, 0, 0], 0, 0, 'temporary'), ([0, 0, 0], 1, 0, 'wait'),
    ([1, 0, 0], 0, 0, 'wait'), ([1, 0, 0], 1, 0, 'temporary'),
    ([1, 1, 1], 0, 0, 'bridge'), ([1, 1, 1], 0, 1, 'formal'),
    ([2, 1, 1], 0, 1, 'complete'), ([2, 1, 1], 1, 0, 'bridge'),
    ([2, 1, 1], 2, 0, 'wait'), ([2, 2, 2], 2, 1, 'complete'),
])
def test_order_and_retry(stages, index, phase, action):
    assert peer.decide(stages, index, phase) == action


@pytest.mark.parametrize('stages', [[0, 1, 0], [2, 1, 0], [0, 0, 0]])
def test_reject_conflict(stages):
    with pytest.raises(ValueError):
        peer.decide(stages, 0, 1)


@pytest.mark.parametrize('scheme', ['http', 'https'])
def test_topology(scheme):
    a = f'a={scheme}://node-a:32380'
    b = f'b={scheme}://node-b:32380'
    assert list(peer.topology(b + ',' + a, scheme)) == ['a', 'b']
    for invalid in (a + ',' + a, a.replace('32380', '32381'), a + ',' + b.replace('node-b', 'node-a')):
        with pytest.raises(ValueError):
            peer.topology(invalid, scheme)


def test_ipv6_peer_urls(monkeypatch):
    cluster_arg = f'b=https://[{NODE_B}]:32380,a=https://[{NODE_A}]:32380'
    assert peer.topology(cluster_arg, 'https') == {'a': NODE_A, 'b': NODE_B}
    cluster = peer.Cluster('ctl', 'https', cluster_arg, 32379, [])
    assert cluster.clients == {
        'a': f'https://[{NODE_A}]:32379',
        'b': f'https://[{NODE_B}]:32379',
    }
    monkeypatch.setattr(cluster, 'call', lambda endpoints, *args: peer.json.dumps({
        'header': {'member_id': 1, 'cluster_id': 2},
        'members': [
            {'name': 'a', 'ID': 1, 'peerURLs': [f'https://[{NODE_A}]:32380']},
            {'name': 'b', 'ID': 2, 'peerURLs': [f'https://[{NODE_B}]:32380']},
        ],
    }))
    assert cluster.inspect()[0] == [2, 2]


def test_check_retries_transient_member_mismatch(monkeypatch):
    cluster = peer.Cluster('ctl', 'http', 'a=http://a:32380', 32379, [])
    calls = []

    def inspect(name):
        calls.append(name)
        if len(calls) == 1:
            raise ValueError('configured members differ from original cluster')
        return [2], 1, 2

    monkeypatch.setattr(cluster, 'inspect', inspect)
    monkeypatch.setattr(cluster, 'pending', dict)
    monkeypatch.setattr(peer.time, 'sleep', lambda _: None)
    cluster.check()
    assert len(calls) == 2


def test_refuse_empty_data(tmp_path):
    with pytest.raises(ValueError, match='original WAL'):
        peer.run('ctl', 'http', 'https', '', 'etcd', '--name', 'a', '--data-dir', str(tmp_path))


def test_atomic_state(tmp_path):
    path = tmp_path / 'state'
    peer.atomic(path, 'old')
    peer.atomic(path, 'new')
    assert path.read_text() == 'new\n'
    assert list(tmp_path.iterdir()) == [path]


def test_quorum_check_avoids_peer_ports(monkeypatch):
    cluster = peer.Cluster('ctl', 'http', 'a=http://a:32380,b=http://b:32380,c=http://c:32380', 32379, [])
    calls = []

    def call(endpoints, *args):
        calls.append(args[0])
        assert len(endpoints.split(',')) == 3
        if args[0] == 'member':
            return peer.json.dumps({'header': {'member_id': 1, 'cluster_id': 2}, 'members': [
                {'name': n, 'peerURLs': [f'http://{n}:32380']} for n in 'abc']})
        return '{}'

    monkeypatch.setattr(cluster, 'call', call)
    cluster.check()
    assert calls == ['member', 'get']


def test_final_restart_blocks_business(monkeypatch):
    cluster = peer.Cluster('ctl', 'http', 'a=http://a:32380', 32379, [])
    monkeypatch.setattr(cluster, 'inspect', lambda name: ([2], 1, 2))
    monkeypatch.setattr(cluster, 'pending', lambda: {'a': 'http:2'})
    monkeypatch.setattr(peer.time, 'monotonic', iter([0, 151]).__next__)
    with pytest.raises(RuntimeError, match='incomplete'):
        cluster.check()


@pytest.mark.parametrize('target', ['http', 'https'])
def test_repair_single(monkeypatch, target):
    cluster = peer.Cluster('ctl', target, f'a={target}://a:32380', 32379, [])
    actions = []
    monkeypatch.setattr(cluster, 'inspect', lambda name: ([2 if actions else 0], 1, 255))
    monkeypatch.setattr(cluster, 'pending', dict)
    monkeypatch.setattr(cluster, 'call', lambda *args: actions.append(args))
    monkeypatch.setattr(peer.time, 'sleep', lambda _: None)
    cluster.check(repair=True)
    assert actions == [(f'{target}://a:32379', 'member', 'update', 'ff', f'--peer-urls={target}://a:32380')]


class _Child:
    def __init__(self, cmd):
        self.cmd = cmd
        self.finished = False
        self.terminated = False
        self.waited = 0

    def poll(self):
        return 0 if self.finished else None

    def terminate(self):
        self.terminated = True
        self.finished = True

    def wait(self, timeout=None):
        self.waited += 1
        self.finished = True
        return 0


class _StatefulCluster:
    def __init__(self, calls, stages, pending=None):
        self.calls = calls
        self.stages = list(stages)
        self.pending_map = dict(pending or {})
        self.clients = {n: f'https://{n}:32379' for n in ('a', 'b')}
        self.prefix = '/_agentos/internal/peer-transition/7/'
        self.ticks = 0

    def inspect(self, name=None):
        self.ticks += 1
        if self.stages == [1, 0] and self.ticks >= 2:
            self.stages = [1, 1]
        return list(self.stages), 7, 11

    def pending(self):
        return dict(self.pending_map)

    def call(self, endpoint, *args):
        self.calls.append(args)
        if args[0] == 'member':
            self.stages[0] = 1 if args[-1].endswith(':32381') else 2
        elif args[0] == 'put':
            self.pending_map[args[1].rsplit('/', 1)[-1]] = args[2]
        elif args[0] == 'del':
            self.pending_map.pop(args[1].rsplit('/', 1)[-1], None)
        return ''


def _prepare_data(tmp_path):
    (tmp_path / 'member' / 'wal').mkdir(parents=True)
    (tmp_path / 'member' / 'snap').mkdir(parents=True)
    (tmp_path / 'member' / 'snap' / 'db').write_text('db')
    return [
        '--name', 'a', '--data-dir', str(tmp_path),
        '--listen-peer-urls', 'https://a:32380',
        '--initial-advertise-peer-urls', 'https://a:32380',
        '--advertise-client-urls', 'https://a:32379',
        '--trusted-ca-file', '/run/ca.crt',
        '--cert-file', '/run/server.crt',
        '--key-file', '/run/server.key',
    ]


def _install_runtime(monkeypatch):
    calls, probes, children = [], [], []
    clock = [0]

    def popen(cmd):
        child = _Child(cmd)
        children.append(child)
        return child

    def sleep(_):
        clock[0] += 1
        if clock[0] > 20:
            raise RuntimeError('migration loop did not converge')

    monkeypatch.setattr(peer, 'probe', lambda host, port, flags, cid: probes.append((host, port, list(flags), cid)))
    monkeypatch.setattr(peer.subprocess, 'Popen', popen)
    monkeypatch.setattr(peer.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(peer.time, 'sleep', sleep)
    return calls, probes, children


def test_run_execs_directly_when_marker_matches(tmp_path, monkeypatch):
    args = _prepare_data(tmp_path)
    (tmp_path / 'agentos-peer-scheme').write_text('https\n')
    seen = []

    def execv(binary, argv):
        seen.append((binary, argv))
        raise SystemExit(0)

    monkeypatch.setattr(peer.os, 'execv', execv)
    with pytest.raises(SystemExit):
        peer.run('ctl', 'http', 'https', 'a=https://a:32380', '/bin/etcd', *args)
    assert seen == [('/bin/etcd', ['/bin/etcd', *args])]
    assert not (tmp_path / '.peer-migration.json').exists()


def test_run_phase_zero_moves_to_temporary_peer(tmp_path, monkeypatch):
    args = _prepare_data(tmp_path)
    calls, probes, children = _install_runtime(monkeypatch)
    cluster = _StatefulCluster(calls, [0, 0], pending={'b': 'https:11'})
    monkeypatch.setattr(peer, 'Cluster', lambda *a: cluster)
    result = peer.run('ctl', 'http', 'https', 'a=https://a:32380,b=https://b:32380', '/bin/etcd', *args)
    assert result == 42
    assert probes == [
        ('a', 32381, ['--cacert', '/run/ca.crt', '--cert', '/run/server.crt', '--key', '/run/server.key'], 7),
        ('b', 32381, ['--cacert', '/run/ca.crt', '--cert', '/run/server.crt', '--key', '/run/server.key'], 7),
    ]
    assert calls == [
        ('put', cluster.prefix + 'a', 'https:11'),
        ('member', 'update', format(11, 'x'), '--peer-urls=https://a:32381'),
    ]
    saved = json.loads((tmp_path / '.peer-migration.json').read_text())
    assert saved['phase'] == 1
    assert saved['identity'] == [7, 11]
    assert children[0].terminated


def test_run_phase_one_switches_to_formal_peer(tmp_path, monkeypatch):
    args = _prepare_data(tmp_path)
    (tmp_path / '.peer-migration.json').write_text(json.dumps({
        'nodes': {'a': 'a', 'b': 'b'}, 'name': 'a', 'target': 'https',
        'source': 'http', 'phase': 1, 'identity': [7, 11],
    }) + '\n')
    calls, probes, children = _install_runtime(monkeypatch)
    cluster = _StatefulCluster(calls, [1, 1], pending={'a': 'https:11', 'b': 'https:11'})
    monkeypatch.setattr(peer, 'Cluster', lambda *a: cluster)
    result = peer.run('ctl', 'http', 'https', 'a=https://a:32380,b=https://b:32380', '/bin/etcd', *args)
    assert result == 42
    assert probes == [
        ('a', 32380, ['--cacert', '/run/ca.crt', '--cert', '/run/server.crt', '--key', '/run/server.key'], 7),
    ]
    assert calls == [
        ('member', 'update', format(11, 'x'), '--peer-urls=https://a:32380'),
    ]
    saved = json.loads((tmp_path / '.peer-migration.json').read_text())
    assert saved['phase'] == 2
    assert children[0].terminated


def test_run_phase_two_writes_marker_and_cleans_state(tmp_path, monkeypatch):
    args = _prepare_data(tmp_path)
    state = tmp_path / '.peer-migration.json'
    state.write_text(json.dumps({
        'nodes': {'a': 'a'}, 'name': 'a', 'target': 'https',
        'source': 'http', 'phase': 2, 'identity': [7, 11],
    }) + '\n')
    calls, _, children = _install_runtime(monkeypatch)
    cluster = _StatefulCluster(calls, [2], pending={'a': 'https:11'})
    monkeypatch.setattr(peer, 'Cluster', lambda *a: cluster)
    result = peer.run('ctl', 'http', 'https', 'a=https://a:32380', '/bin/etcd', *args)
    assert result == 1
    assert calls == [('del', cluster.prefix + 'a')]
    assert (tmp_path / 'agentos-peer-scheme').read_text() == 'https\n'
    assert not state.exists()
    assert children[0].waited == 1
    assert not children[0].terminated

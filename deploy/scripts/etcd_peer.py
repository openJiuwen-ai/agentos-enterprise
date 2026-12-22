"""在原 etcd unit 中按成员顺序迁移 Peer，不重建数据目录。"""
import base64
import json
import http.client
import mmap
import os
import ssl
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit


def atomic(path, text):
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as out:
        out.write(text + '\n')
        out.flush()
        os.fsync(out.fileno())
    os.replace(out.name, path)
    fd = os.open(path.parent, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def host_url(host):
    return f'[{host}]' if ':' in host else host


def topology(cluster, target):
    if target not in ('http', 'https'):
        raise ValueError('invalid target scheme')
    nodes = {}
    for item in cluster.split(','):
        name, url = item.split('=', 1)
        host = urlsplit(url).hostname
        if not name or not host:
            raise ValueError('invalid or duplicate peer: ' + item)
        if name in nodes or host in nodes.values() or url != f'{target}://{host_url(host)}:32380':
            raise ValueError('invalid or duplicate peer: ' + item)
        nodes[name] = host
    return dict(sorted(nodes.items()))


def decide(stages, index, phase):
    # 先全部转到临时端口，再依次完成双 TLS、正式端口和临时端口清理。
    if stages != sorted(stages, reverse=True) or max(stages) - min(stages) > 1:
        raise ValueError('unexpected peer transition order')
    stage = stages[index]
    if stage < phase:
        raise ValueError('local phase ahead of committed membership')
    if len(stages) == 1:
        return 'complete' if stage == 2 else 'direct'
    if stage == 0:
        return 'temporary' if stages.index(0) == index else 'wait'
    if stage == 2:
        return 'complete'
    if 0 in stages or stages.index(1) != index:
        return 'wait'
    return 'bridge' if phase == 0 else 'formal'


def probe(host, port, flags, cid):
    # 完整请求可检测握手后才返回的双向认证错误，并确认对端属于原集群。
    if flags:
        ctx = ssl.create_default_context(cafile=option(flags, 'cacert'))
        ctx.load_cert_chain(option(flags, 'cert'), option(flags, 'key'))
        conn = http.client.HTTPSConnection(host, port, timeout=2, context=ctx)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=2)
    try:
        conn.request('GET', '/members')
        response = conn.getresponse()
        if response.status != 200 or response.getheader('X-Etcd-Cluster-ID') != format(cid, 'x'):
            raise OSError(f'wrong peer at {host}:{port}')
    finally:
        conn.close()


def option(args, key):
    return args[args.index('--' + key) + 1]


class Cluster:
    def __init__(self, ctl, target, cluster, port, flags):
        self.nodes = topology(cluster, target)
        self.target = target
        self.ctl = [ctl, '--dial-timeout=2s', '--command-timeout=4s', *flags]
        self.clients = {k: f'{target}://{host_url(v)}:{port}' for k, v in self.nodes.items()}

    def call(self, endpoint, *args):
        result = subprocess.run([*self.ctl, '--endpoints=' + endpoint, *args], timeout=12,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True)
        if result.returncode:
            raise OSError(result.stderr[-400:])
        return result.stdout

    def inspect(self, name=None):
        endpoints = ','.join(self.clients.values())
        if name:
            self.call(endpoints, 'endpoint', 'health')
        # 普通启动使用可用的多数派，不要求所有成员同时在线。
        data = json.loads(self.call(self.clients[name] if name else endpoints, 'member', 'list', '-w', 'json'))
        members = {m.get('name'): m for m in data['members']}
        if members.keys() != self.nodes.keys() or len(members) != len(data['members']):
            raise ValueError('configured members differ from original cluster')
        stages = []
        source = 'http' if self.target == 'https' else 'https'
        for key, host in self.nodes.items():
            m = members[key]
            if m.get('isLearner') or len(m['peerURLs']) != 1:
                raise ValueError('expected one peer URL per voting member')
            urls = [f'{source}://{host_url(host)}:32380', f'{self.target}://{host_url(host)}:32381',
                    f'{self.target}://{host_url(host)}:32380']
            stages.append(urls.index(m['peerURLs'][0]))
        mid = data['header']['member_id']
        if name and mid != members[name]['ID']:
            raise ValueError('unexpected local member identity')
        self.prefix = '/_agentos/internal/peer-transition/%x/' % data['header']['cluster_id']
        return stages, data['header']['cluster_id'], mid

    def pending(self):
        # 线性一致读同时验证 quorum。仅迁移进程写入自己的保留键。
        data = json.loads(self.call(','.join(self.clients.values()), 'get', self.prefix, '--prefix', '-w', 'json'))
        return {base64.b64decode(k['key']).decode()[len(self.prefix):]: base64.b64decode(k['value']).decode()
                for k in data.get('kvs', [])}

    def check(self, repair=False):
        deadline = time.monotonic() + 150
        while True:
            try:
                name = next(iter(self.nodes)) if repair else None
                stages, _, mid = self.inspect(name)
                if not self.pending():
                    if min(stages) == 2:
                        return
                    # 旧版单机可能仅刷新标记。仅限本机 init 且实际只有一个同地址成员。
                    if repair and stages == [0]:
                        url = f'{self.target}://{host_url(self.nodes[name])}:32380'
                        self.call(self.clients[name], 'member', 'update', format(mid, 'x'), '--peer-urls=' + url)
                reason = 'peer transition incomplete'
            except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
                reason = str(exc)
            if time.monotonic() > deadline:
                raise RuntimeError(reason)
            time.sleep(1)


BOLT_MAGIC = 0xED0CDAED
BOLT_BRANCH = 0x01
BOLT_LEAF = 0x02
BOLT_BUCKET = 0x01
BOLT_PAGE_HEADER = 16
BOLT_ELEMENT = 16
BOLT_MAX_DEPTH = 64


def _bolt_meta(data):
    if len(data) < BOLT_PAGE_HEADER + 64:
        raise ValueError('truncated bbolt meta page')
    page_size = None
    best = None
    for index in (0, 1):
        offset = 0 if page_size is None else page_size
        if offset + BOLT_PAGE_HEADER + 64 > len(data):
            break
        magic = struct.unpack_from('<I', data, offset + 16)[0]
        if magic != BOLT_MAGIC:
            if index == 0:
                raise ValueError('not a bbolt database')
            break
        version, stored_size = struct.unpack_from('<II', data, offset + 20)
        if index == 0:
            if version != 2 or stored_size < 512 or stored_size & (stored_size - 1):
                raise ValueError('unsupported bbolt meta page')
            page_size = stored_size
        root = struct.unpack_from('<Q', data, offset + 32)[0]
        txid = struct.unpack_from('<Q', data, offset + 64)[0]
        if not root or root * page_size + 1 > len(data):
            raise ValueError('invalid bbolt root page')
        if best is None or txid > best[2]:
            best = (root, page_size, txid)
    if best is None:
        raise ValueError('missing bbolt meta page')
    return best[0], best[1]


def _bolt_leaf_items(data, offset, count):
    if count > 65535 or offset + BOLT_PAGE_HEADER + count * BOLT_ELEMENT > len(data):
        raise ValueError('truncated bbolt leaf page')
    items = []
    for index in range(count):
        element = offset + BOLT_PAGE_HEADER + index * BOLT_ELEMENT
        flags, pos, ksize, vsize = struct.unpack_from('<IIII', data, element)
        key_start = element + pos
        value_start = key_start + ksize
        if pos < BOLT_PAGE_HEADER or value_start + vsize > len(data):
            raise ValueError('truncated bbolt leaf element')
        key = bytes(data[key_start:value_start])
        value = bytes(data[value_start:value_start + vsize])
        items.append((key, flags, value))
    return items


def _bolt_page_items(data, offset, page_size, depth):
    if depth > BOLT_MAX_DEPTH:
        raise ValueError('bbolt page nesting too deep')
    if offset < 0 or offset + BOLT_PAGE_HEADER > len(data):
        raise ValueError('truncated bbolt page')
    _, flags, count, overflow = struct.unpack_from('<QHHI', data, offset)
    span = page_size * (1 + overflow)
    if span <= 0 or offset + span > len(data):
        raise ValueError('bbolt page exceeds database')
    if flags & BOLT_LEAF:
        return _bolt_leaf_items(data, offset, count)
    if flags & BOLT_BRANCH:
        items = []
        for index in range(count):
            element = offset + BOLT_PAGE_HEADER + index * BOLT_ELEMENT
            if element + BOLT_ELEMENT > len(data):
                raise ValueError('truncated bbolt branch page')
            _, _, child = struct.unpack_from('<IIQ', data, element)
            if not child or child * page_size >= len(data):
                raise ValueError('invalid bbolt child page')
            items.extend(_bolt_page_items(data, child * page_size, page_size, depth + 1))
        return items
    raise ValueError(f'unsupported bbolt page flags: {flags:#x}')


def _bolt_bucket_items(data, value, page_size, depth):
    if len(value) < 16:
        raise ValueError('truncated bbolt bucket')
    root = struct.unpack_from('<Q', value, 0)[0]
    if root:
        return _bolt_page_items(data, root * page_size, page_size, depth)
    # 小 bucket 以 inline page 形式直接存放在 value[16:] 中。
    inline = value[16:]
    if len(inline) < BOLT_PAGE_HEADER:
        raise ValueError('truncated inline bbolt bucket')
    _, flags, count, _ = struct.unpack_from('<QHHI', inline, 0)
    if not (flags & BOLT_LEAF):
        raise ValueError('inline bbolt bucket is not a leaf page')
    return _bolt_leaf_items(inline, 0, count)


def detect_scheme(directory):
    db = Path(directory) / 'member' / 'snap' / 'db'
    if not db.is_file():
        raise ValueError('missing etcd backend database')
    with db.open('rb') as source:
        if os.fstat(source.fileno()).st_size == 0:
            raise ValueError('empty etcd backend database')
        with mmap.mmap(source.fileno(), 0, access=mmap.ACCESS_READ) as data:
            root, page_size = _bolt_meta(data)
            entries = _bolt_page_items(data, root * page_size, page_size, 0)
            members = None
            for key, flags, value in entries:
                if key == b'members' and flags & BOLT_BUCKET:
                    members = _bolt_bucket_items(data, value, page_size, 1)
                    break
            if not members:
                raise ValueError('etcd backend has no members bucket')
            schemes = set()
            for _, flags, value in members:
                if flags & BOLT_BUCKET:
                    continue
                member = json.loads(value.decode('utf-8'))
                urls = member.get('peerURLs') if isinstance(member, dict) else None
                if not isinstance(urls, list) or not urls:
                    raise ValueError('etcd member has no peer URLs')
                for url in urls:
                    scheme = urlsplit(str(url)).scheme.lower()
                    if scheme not in ('http', 'https'):
                        raise ValueError(f'unsupported etcd peer URL: {url}')
                    schemes.add(scheme)
            if len(schemes) != 1:
                raise ValueError('cannot determine a single etcd peer scheme')
            return next(iter(schemes))


def run(ctl, source, target, cluster, binary, *argv):
    args = list(argv)
    name = option(args, 'name')
    directory = Path(option(args, 'data-dir'))
    marker = directory / 'agentos-peer-scheme'
    state = directory / '.peer-migration.json'
    if not (directory / 'member' / 'wal').is_dir() or not (directory / 'member' / 'snap' / 'db').is_file():
        raise ValueError('refusing migration without original WAL and backend')
    if not state.exists() and marker.exists() and marker.read_text().strip() == target:
        os.execv(binary, [binary, *args])
    nodes = topology(cluster, target)
    host = nodes[name]
    index = list(nodes).index(name)
    if option(args, 'listen-peer-urls') != f'{target}://{host_url(host)}:32380':
        raise ValueError('peer address mismatch')
    record = {'nodes': nodes, 'name': name, 'target': target, 'source': source, 'phase': 0}
    if state.exists():
        saved = json.loads(state.read_text())
        if any(saved[k] != record[k] for k in ('nodes', 'name', 'target')):
            raise ValueError('topology or target changed during migration')
        record = saved
    source = record['source']
    phase = record['phase']
    if source not in ('http', 'https') or source == target or phase not in (0, 1, 2):
        raise ValueError('invalid transition state')
    atomic(state, json.dumps(record))

    flags = []
    if target == 'https':
        ca, cert, key = [option(args, flag) for flag in ('trusted-ca-file', 'cert-file', 'key-file')]
        flags = ['--cacert', ca, '--cert', cert, '--key', key]
    elif phase == 0:
        args.extend(['--peer-trusted-ca-file', os.environ['AGENTOS_CERT_CA'],
                     '--peer-cert-file', os.environ['AGENTOS_CERT_COMMON_CERT'],
                     '--peer-key-file', os.environ['AGENTOS_CERT_COMMON_KEY'], '--peer-client-cert-auth=true'])
    client = Cluster(ctl, target, cluster, urlsplit(option(args, 'advertise-client-urls')).port, flags)
    original = f'{source}://{host_url(host)}:32380'
    temporary = f'{target}://{host_url(host)}:32381'
    formal = f'{target}://{host_url(host)}:32380'
    listen = [original] if not phase else [temporary, formal]
    if not phase and len(nodes) > 1:
        listen.append(temporary)
    if phase != 2:
        args[args.index('--listen-peer-urls') + 1] = ','.join(listen)
        args[args.index('--initial-advertise-peer-urls') + 1] = listen[0]
    child = subprocess.Popen([binary, *args])
    deadline = time.monotonic() + 300
    try:
        while child.poll() is None and time.monotonic() < deadline:
            try:
                stages, cid, mid = client.inspect(name)
                if 'identity' not in record:
                    record['identity'] = [cid, mid]
                    atomic(state, json.dumps(record))
                if record['identity'] != [cid, mid]:
                    raise ValueError('cluster or member ID changed')
                action = decide(stages, index, phase)
                pending = client.pending()
                token = f'{target}:{mid}'
                if name in pending and pending[name] != token:
                    raise ValueError('unexpected migration owner')
                if phase == 2:
                    # 只有正式进程通过健康和身份校验后才撤销准入屏障。
                    if name in pending:
                        client.call(client.clients[name], 'del', client.prefix + name)
                    atomic(marker, target)
                    state.unlink()
                    return child.wait() or 1
                if stages[index] == 0:
                    if len(nodes) > 1:
                        for address in nodes.values():
                            probe(address, 32381, flags, cid)
                    if name not in pending:
                        client.call(client.clients[name], 'put', client.prefix + name, token)
                        pending[name] = token
                    if set(pending) != set(nodes):
                        action = 'wait'
                if action == 'bridge' and index and list(nodes)[index - 1] in pending:
                    action = 'wait'
                if action in ('bridge', 'complete'):
                    record['phase'] = 1 if action == 'bridge' else 2
                    atomic(state, json.dumps(record))
                    return 42
                if action in ('temporary', 'formal', 'direct'):
                    port = 32381 if action == 'temporary' else 32380
                    if action == 'formal':
                        probe(host, port, flags, cid)
                    client.call(client.clients[name], 'member', 'update', format(mid, 'x'),
                                '--peer-urls=' + (temporary if port == 32381 else formal))
            except (OSError, subprocess.TimeoutExpired) as exc:
                print('waiting for original etcd cluster:', exc, file=sys.stderr)
            time.sleep(1)
        raise RuntimeError('etcd exited or migration timed out')
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait(timeout=12)


if __name__ == '__main__':
    os.environ['ETCDCTL_API'] = '3'
    if sys.argv[1] in ('check', 'repair-single'):
        Cluster(*sys.argv[2:6], sys.argv[6:]).check(sys.argv[1] == 'repair-single')
    elif sys.argv[1] == 'run':
        sys.exit(run(*sys.argv[2:]))
    elif sys.argv[1] == 'detect-scheme' and len(sys.argv) == 3:
        try:
            print(detect_scheme(sys.argv[2]))
        except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SystemExit(f'cannot determine etcd peer scheme: {exc}')
    else:
        raise SystemExit('expected run, check, repair-single or detect-scheme')

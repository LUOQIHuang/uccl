"""Two machines, one explicitly selected physical GPU per node."""
import argparse
from collections import deque
import ipaddress
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import subprocess
import sys
import traceback

from build import HERE, ROOT, build, digest, source_id
from metrics import report


def read(path):
    try:
        return path.read_text().strip()
    except OSError:
        return None


def inventory():
    print(socket.gethostname(), platform.release(), sys.executable)
    for cmd in (['mx-smi'], ['ip', '-br', '-4', 'addr']):
        if shutil.which(cmd[0]):
            subprocess.run(cmd, check=False, timeout=30)
    print('URMA devices:', sorted(p.name for p in Path('/dev/uburma').glob('*')))
    print('P2P bridge:', Path('/sys/module/udma_metax_p2p_bridge').exists(),
          'runpm_link:', read(Path('/sys/module/metax/parameters/runpm_link')))
    for p in Path('/sys/class/infiniband').glob('*/ports/1'):
        print('HCA:', p.parents[1].name, read(p / 'state'), read(p / 'active_mtu'))
        for gid in sorted((p / 'gids').glob('*')):
            val = read(gid)
            if val and int(ipaddress.IPv6Address(val)):
                print('  GID', gid.name, val, read(p / 'gid_attrs/types' / gid.name),
                      read(p / 'gid_attrs/ndevs' / gid.name))
    print('MACA_PATH:', os.getenv('MACA_PATH'), 'cucc:', shutil.which('cucc'))
    for root in ('/usr/include/ub/umdk/urma','/usr/include/umdk','/usr/include/urma',
                 '/usr/local/include','/usr/include','/usr/lib64','/usr/local/lib64',
                 '/usr/lib/aarch64-linux-gnu','/usr/lib/x86_64-linux-gnu'):
        for name in ('urma_api.h', 'liburma.so'):
            p = Path(root) / name
            if p.is_file():
                print(name, p)


def parse(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('action', choices=['inventory', 'plan', 'build', 'check', 'smoke', 'run'])
    p.add_argument('--job')
    p.add_argument('--backend', choices=['verbs', 'urma', 'both'], default='both')
    p.add_argument('--suite', choices=['normal', 'ops', 'all'], default='all')
    p.add_argument('--fence', choices=['on', 'tail-off', 'compare'], default='on',
                   help='tail-off affects only URMA rank 1 data Tail FADD')
    p.add_argument('--tokens', default='4096')
    p.add_argument('--sizes', default='4096,229888,459264')
    p.add_argument('--directions', default='duplex', help='duplex,0to1,1to0')
    p.add_argument('--warmups', type=int, default=5)
    p.add_argument('--samples', type=int, default=10)
    p.add_argument('--repeats', type=int, default=3)
    p.add_argument('--timeout', type=int, default=1200)
    p.add_argument('--normal-only-build', action='store_true')
    p.add_argument('--quiet-study', action='store_true',
                   help='cached Dispatch only, original vs guarded URMA QUIET and GPU probes')
    p.add_argument('--normal-pair', action='store_true',
                   help='time and validate cached Dispatch feeding Combine in the same iteration')
    a = p.parse_args(argv)
    if a.normal_pair and a.quiet_study:
        p.error('select either --normal-pair or --quiet-study')
    if a.normal_pair or a.quiet_study:
        if a.fence != 'on' or a.suite == 'ops':
            p.error('QUIET comparisons require fence on and Normal')
        a.normal_only_build = True
        a.suite = 'normal'
    if a.action in ('smoke', 'run', 'check') and not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', a.job or ''):
        p.error('set --job using letters, digits, dash or underscore')
    if a.normal_only_build and a.suite != 'normal':
        p.error('--normal-only-build needs --suite normal')
    if a.backend == 'verbs' and a.fence != 'on':
        p.error('--fence is URMA-only')
    try:
        a.tokens = list(map(int, a.tokens.split(',')))
        a.sizes = list(map(int, a.sizes.split(',')))
    except ValueError:
        p.error('invalid --tokens or --sizes')
    a.directions = a.directions.split(',')
    if any(len(set(v)) != len(v) for v in (a.tokens, a.sizes, a.directions)):
        p.error('duplicate list items')
    if set(a.directions) - {'duplex', '0to1', '1to0'}:
        p.error('invalid --directions')
    if any(t < 64 or t > 4096 for t in a.tokens) or any(
            b < 4 or b > 1048576 or b % 4 for b in a.sizes):
        p.error('tokens 64..4096, sizes 4..1048576 aligned to 4')
    if not (1 <= a.warmups <= 1000 and 3 <= a.samples <= 2000 and
            1 <= a.repeats <= 20 and a.timeout > 0):
        p.error('invalid warmups, samples, repeats or timeout')
    if a.action == 'smoke':
        a.tokens, a.sizes, a.directions = [128], [4096], ['duplex']
        a.repeats, a.warmups, a.samples = 1, 1, 3
    return a


def plan(a):
    variants = []
    if a.backend != 'urma':
        variants.append(('verbs', 'on'))
    if a.backend != 'verbs':
        variants.extend(('urma', f) for f in (['on', 'tail-off'] if a.fence == 'compare' else [a.fence]))
    cases = []
    for i in range(a.repeats):
        for backend, fence in (variants if i % 2 == 0 else reversed(variants)):
            for tokens in ((a.tokens if a.suite != 'ops' else []) + ([0] if a.suite != 'normal' else [])):
                cases.append(dict(repeat=i+1, backend=backend, fence=fence, tokens=tokens,
                                  suite='normal' if tokens else 'ops', directions=a.directions,
                                  sizes=a.sizes, warmups=a.warmups, samples=a.samples))
    if a.quiet_study or a.normal_pair:
        expanded = []
        for c in cases:
            modes = ['stock', 'guard4'] if c['backend'] == 'urma' else ['stock']
            if c['repeat'] % 2 == 0:
                modes.reverse()
            if a.normal_pair:
                c['normal_pair'] = True
            expanded.extend(dict(c, quiet=mode) for mode in modes)
        return expanded
    return cases


def require(key):
    value = os.getenv(key)
    if not value:
        raise ValueError(f'Set {key} in local.sh')
    return value


def environment(backend, rank, fence, build_only=False):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(('UCCL_', 'NORMAL_', 'PARITY_', 'VB_', 'DIAG_'))
           and k not in ('LD_PRELOAD', 'PYTHONPATH', 'PYTHONOPTIMIZE', 'UMDK_HOME',
                         'URMA_INCLUDE_DIR', 'URMA_LIBRARY_DIR', 'TORCHELASTIC_USE_AGENT_STORE')}
    if backend == 'urma':
        for key in ('URMA_INCLUDE_DIR', 'URMA_LIBRARY_DIR'):
            env[key] = str(Path(require(key)).resolve())
        env['LD_LIBRARY_PATH'] = env['URMA_LIBRARY_DIR'] + ':' + env.get('LD_LIBRARY_PATH', '')
    gpu = require('RETEST_GPU')
    if not gpu.isdigit():
        raise ValueError('select one numeric RETEST_GPU')
    env.update(CUDA_VISIBLE_DEVICES=gpu, MACA_VISIBLE_DEVICES=gpu,
               UCCL_EP_TRANSPORT=backend, UCCL_EP_DISABLE_CPU_AFFINITY='1',
               UCCL_RDMA_ADAPTIVE_SLEEP='0', UCCL_IB_MAX_INFLIGHT_NORMAL='8',
               MCCL_IB_DISABLE='1', NCCL_IB_DISABLE='1', PYTHONUNBUFFERED='1')
    if build_only:
        return env
    iface = require('RETEST_IFACE')
    socket.if_nametoindex(iface)
    ip = str(ipaddress.IPv4Address(require('RETEST_MASTER')))
    pci = require('RETEST_GPU_PCI').lower()
    if not re.fullmatch(r'[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]', pci):
        raise ValueError('RETEST_GPU_PCI format: 0000:ab:00.0')
    env.update(MASTER_ADDR=ip, RANK=str(rank), LOCAL_RANK='0', WORLD_SIZE='2', LOCAL_WORLD_SIZE='1',
               UCCL_SOCKET_IFNAME='='+iface, NCCL_SOCKET_IFNAME=iface, MCCL_SOCKET_IFNAME=iface)
    if backend == 'urma':
        dev = require('RETEST_URMA_DEVICE')
        if 'bonding' in dev or '/' in dev or not (Path('/dev/uburma') / dev).exists():
            raise ValueError(f'No direct URMA device {dev}')
        env.update(UCCL_URMA_TM='rc', UCCL_URMA_DEV_NAME=dev,
                   UCCL_URMA_NORMAL_FADD_FENCE=fence if rank == 1 else 'on',
                   UCCL_URMA_NORMAL_WRITE_ORDER='relax', UCCL_URMA_NORMAL_COMPLETION='all',
                   UCCL_URMA_NORMAL_SUBMIT_SCHEDULE='lane-mixed', UCCL_URMA_NORMAL_RETIRE='ordered')
        print('URMA device', dev, 'P2P bridge:', Path('/sys/module/udma_metax_p2p_bridge').exists(),
              'runpm_link:', read(Path('/sys/module/metax/parameters/runpm_link')))
    else:
        hca, gid = require('RETEST_HCA'), int(require('RETEST_GID'))
        if not re.fullmatch(r'[\w.-]+', hca) or not 0 <= gid < 256:
            raise ValueError('invalid RETEST_HCA or RETEST_GID')
        port = Path('/sys/class/infiniband') / hca / 'ports/1'
        val = read(port / 'gids' / str(gid))
        if not (read(port / 'state') or '').startswith('4:') or not val or not int(ipaddress.IPv6Address(val)):
            raise ValueError(f'Verify active {port}, GID {gid}')
        env.update(UCCL_IB_HCA='='+hca, UCCL_IB_GID_INDEX=str(gid), UCCL_EP_VERBS_REG='dmabuf')
    return env


def main(a):
    if a.action == 'inventory':
        inventory()
        return
    cases = plan(a)
    if a.action == 'plan':
        print(json.dumps(cases, indent=2))
        return
    rank = int(require('RETEST_RANK'))
    port = int(os.getenv('RETEST_PORT', '36500'))
    if rank not in (0, 1) or port < 1024 or port+len(cases) > 65536:
        raise ValueError('invalid rank or TCP port range')
    source = source_id()
    builds = {}
    for backend in dict.fromkeys(c['backend'] for c in cases):
        env = environment(backend, rank, 'on', build_only=True)
        builds[backend] = build(env, backend, source, not a.normal_only_build, a.action == 'build',
                                a.quiet_study or a.normal_pair)
    if a.action == 'build':
        return
    root = HERE / 'results' / a.job / f'node{rank}'
    root.mkdir(parents=True, exist_ok=False)
    print('RESULTS', root)
    status = root / 'status.json'
    campaign = digest([a.job, a.action, cases, source, port, a.normal_only_build])
    status.write_text(json.dumps(dict(state='running', campaign=campaign)))
    dest = root
    try:
        if a.action == 'check':
            cases = [next(c for c in cases if c['backend'] == b) for b in builds]
        for index, case in enumerate(cases):
            dest = root / f'case{index:03d}'
            dest.mkdir()
            print(index+1, '/', len(cases), case, 'log:', dest / 'console.log')
            backend = case['backend']
            env = environment(backend, rank, case['fence'])
            env['MASTER_PORT'] = str(port + index)
            info = dict(case=case, campaign=campaign, index=index, action=a.action, rank=rank,
                        build=builds[backend], host=socket.gethostname(), kernel=platform.release(),
                        bridge=Path('/sys/module/udma_metax_p2p_bridge').exists(),
                        runpm_link=read(Path('/sys/module/metax/parameters/runpm_link')),
                        boot=read(Path('/proc/sys/kernel/random/boot_id')),
                        env={k:v for k,v in env.items() if k.startswith(('UCCL_', 'MASTER_', 'MCCL_SOCKET', 'NCCL_SOCKET'))
                             or k in ('CUDA_VISIBLE_DEVICES','MACA_VISIBLE_DEVICES','RETEST_GPU_PCI')})
            (dest / 'case.json').write_text(json.dumps(info, indent=2))
            with (dest / 'console.log').open('w') as log:
                subprocess.run([sys.executable, str(HERE / 'worker.py'), str(dest)], env=env,
                               cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                               timeout=a.timeout, check=True)
            if not (dest / 'passed.json').is_file():
                raise RuntimeError(f'Missing successful completion in {dest}')
            if a.action == 'check':
                runtime = json.loads((dest / 'runtime.json').read_text())
                print('CHECK_OK', backend, runtime['gpu'], runtime['pci'], runtime['oob'])
            else:
                if a.normal_pair:
                    import normal_pair
                    normal_pair.report(root)
                elif a.quiet_study:
                    import quiet_study
                    quiet_study.report(root)
                else:
                    report(root)
        status.write_text(json.dumps(dict(state='passed', campaign=campaign, cases=len(cases))))
        print('RETEST_PASSED', root)
    except BaseException:
        status.write_text(json.dumps(dict(state='failed', campaign=campaign, error=traceback.format_exc())))
        if (dest / 'console.log').is_file():
            with (dest / 'console.log').open(errors='replace') as f:
                print(''.join(deque(f, maxlen=30)), file=sys.stderr)
        raise


if __name__ == '__main__':
    main(parse())

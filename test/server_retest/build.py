"""Create an isolated EP build. Never patch the checkout or install a package."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def replace_once(text, old, new):
    if text.count(old) != 1:
        raise RuntimeError(f'EP source changed, review test overlay: {old}')
    return text.replace(old, new)


def stage(ep, ops, quiet=False):
    ep.mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / 'ep/setup.py', ep)
    for sub in ('ep/src', 'ep/include', 'include'):
        shutil.copytree(ROOT / sub, ep.parent / sub, dirs_exist_ok=True)
    binding = ep / 'src/uccl_ep.cc'
    src = binding.read_text(encoding='utf8')
    anchor = '  m.def("get_oob_ip",'
    src = replace_once(src, anchor, '  m.def("retest_gpu_pci", &get_cuda_device_bdf);\n'
                       '  m.def("retest_native_fadd", &retest_native_fadd);\n' + anchor)
    src = 'extern bool retest_native_fadd();\n' + src
    rdma = ep / 'src/rdma.cpp'
    rdma.write_text(replace_once(rdma.read_text(encoding='utf8'), 'bool has_any_nic() {',
                    'bool retest_native_fadd() { return selected_rdma_devices_support_native_atomics(); }\n'
                    'bool has_any_nic() {'), encoding='utf8')
    # A single process owns all proxies on this node. Namespace the shared
    # barrier separately so concurrent jobs never share its counters.
    proxy = ep / 'src/proxy.cpp'
    proxy.write_text(replace_once(proxy.read_text(encoding='utf8'), 'return "/uccl_barrier_" + ip',
                                  'return "/ep_retest_" + std::to_string(getpid()) + "_" + ip'), encoding='utf8')
    if ops:
        shutil.copy2(HERE / 'operators.cu', ep / 'src')
        decl = ('extern "C" void retest_launch(uint64_t const*, int, int, int, int, int, '
                'uint64_t, uintptr_t);\n')
        src = replace_once(src, 'namespace nb = nanobind;', decl + 'namespace nb = nanobind;')
        anchor = '  int get_num_rdma_ranks() const'
        src = replace_once(src, anchor, (HERE / 'methods.inc').read_text() + '\n' + anchor)
        anchor = '      .def("get_num_rdma_ranks",'
        src = replace_once(src, anchor,
                           '      .def("retest_op", &Buffer::retest_op)\n'
                           '      .def("retest_counters", &Buffer::retest_counters)\n' + anchor)
    if quiet:
        from quiet_overlay import overlay
        src = overlay(ep, src, replace_once)
    binding.write_text(src, encoding='utf8')


def source_id():
    paths = [ROOT / 'ep/setup.py', HERE / 'operators.cu', HERE / 'methods.inc', HERE / 'quiet_probe.inc']
    for sub in ('ep/src', 'ep/include', 'include'):
        paths.extend(p for p in (ROOT / sub).rglob('*') if p.is_file() and
                     p.suffix in ('.cu', '.cc', '.cpp', '.cuh', '.hpp', '.h', '.inc', '.inl'))
    paths.extend((ROOT / 'ep/bench' / name) for name in ('utils.py', 'buffer.py', 'test_internode.py'))
    paths.extend(HERE.glob('*.py'))
    paths.extend([HERE.parent / 'verbs_baseline/common.py', HERE.parent / 'verbs_diag/profile_support.py'])
    return digest({p.relative_to(ROOT).as_posix(): sha(p) for p in paths})


def build(env, backend, source, ops, compile_now, quiet=False):
    env.update(USE_METAX='1', USE_URMA=str(int(backend == 'urma')), USE_URMA_METAX='0',
               USE_LIBFABRIC_CXI='0', USE_DMABUF='1', MAX_NUM_GPUS='1',
               NUM_MAX_NVL_PEERS='1', PER_EXPERT_BATCHING='0',
               MAX_JOBS=env.get('MAX_JOBS', '4'))
    sdk = {}
    if backend == 'urma':
        inc, lib = (Path(env[k]) for k in ('URMA_INCLUDE_DIR', 'URMA_LIBRARY_DIR'))
        for p in (inc / 'urma_api.h', inc / 'urma_types.h', lib / 'liburma.so'):
            if not p.is_file():
                raise RuntimeError(f'URMA SDK missing: {p}')
        sdk = {p.name: sha(p) for p in inc.glob('*.h')}
        sdk['liburma.so'] = sha(lib / 'liburma.so')
    versions = subprocess.check_output(
        [sys.executable, '-c', 'import torch,nanobind;print(torch.__version__,nanobind.__version__)'],
        env=env, text=True).strip().splitlines()[-1]
    request = dict(source=source, backend=backend, operators=ops, quiet=quiet, sdk=sdk, python=sys.version,
                   tag=env.get('RETEST_BUILD_TAG', ''),
                   packages=versions, maca=env['MACA_PATH'], target=env['CUCC_TARGETS'])
    folder = HERE / 'build' / socket.gethostname() / backend / digest(request)[:20]
    manifest = folder / 'manifest.json'
    if not manifest.exists():
        if not compile_now:
            raise RuntimeError(f'No matching build at {folder}. Run build with the same options.')
        ep = folder / 'tree/ep'
        stage(ep, ops, quiet)
        cmd = [sys.executable, 'setup.py', 'build_ext', '--build-lib', str(folder / 'lib'),
               '--build-temp', str(folder / 'obj')]
        print('Compiling', backend, 'log:', folder / 'build.log')
        with (folder / 'build.log').open('a') as log:
            subprocess.run(cmd, cwd=ep, env=env, stdout=log, stderr=subprocess.STDOUT, check=True)
        module, = (folder / 'lib').glob('ep*.so')
        if source_id() != source:
            raise RuntimeError('Sources changed during build')
        manifest.write_text(json.dumps(dict(request=request, module=str(module),
                                            sha256=sha(module)), indent=2))
    data = json.loads(manifest.read_text())
    if data['request'] != request or sha(Path(data['module'])) != data['sha256']:
        raise RuntimeError(f'Build manifest mismatch: {manifest}')
    print('BUILD_OK', backend, manifest)
    return data

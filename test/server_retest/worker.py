"""One fresh process per case. No persistent worker state across transports."""
from datetime import timedelta
import faulthandler
import hashlib
import json
import os
from pathlib import Path
import sys
import types

from build import HERE, ROOT, replace_once, sha
from metrics import op_plan, sends, stats_row

sys.path.insert(0, str(HERE.parent / 'verbs_baseline'))
import common

OPS = ('quiet', 'barrier', 'marker', 'write', 'fadd', 'write_fadd')


def normal_source(quiet=False, pair=False):
    text = (ROOT / 'ep/bench/test_internode.py').read_text(encoding='utf8')
    text = common.profile_support.prepare_benchmark(text, 'boundaries')
    anchor = '    # Tune dispatch performance'
    text = replace_once(text, anchor, '    record_route(topk_idx, num_rdma_token_sent)\n' + anchor)
    if pair:
        # Preserve setup, routing and original assertions, replace only tuning.
        layout = text.index('    t = bench(lambda: buffer.get_dispatch_layout(')
        text = text[:layout] + text[text.index('    group.barrier()', layout):]
        start = text.index(anchor)
        stop = text.index('    return hash_value', start)
        text = text[:start] + """    run_pair(buffer, x_pure_rand, is_token_in_rank,
             num_tokens_per_rank, num_tokens_per_rdma_rank, num_tokens_per_expert,
             num_sms, nvl_buffer_size, rdma_buffer_size)
""" + text[stop:]
    elif quiet:
        # Preserve all correctness loops, skip the later Combine tuning.
        text = replace_once(text, '    dispatch_config = Config(',
                            '    return hash_value\n    dispatch_config = Config(')
    return compile(text, 'test_internode.py', 'exec')


def load(info, dest):
    cfg = info['case']
    ep, runtime = common.load_extension(Path(info['build']['module']))
    import torch
    import torch.distributed as dist
    if not __debug__ or torch.cuda.device_count() != 1:
        raise RuntimeError('Use non-optimized Python and exactly one visible GPU')
    torch.cuda.set_device(0)
    pci = ep.retest_gpu_pci(0).lower()
    runtime.update(pci=pci, gpu=torch.cuda.get_device_name(0), physical_rank=ep.get_physical_gpu_rank(0),
                   oob=ep.get_oob_ip(), wire=ep.get_urma_mode_version(),
                   backend=os.environ['UCCL_EP_TRANSPORT'], fence=ep.get_urma_normal_fadd_fence(),
                   cpus=sorted(os.sched_getaffinity(0)))
    (dest / 'runtime.json').write_text(json.dumps(runtime, indent=2))
    if pci != os.environ['RETEST_GPU_PCI'].lower() or runtime['physical_rank'] < 0:
        raise RuntimeError(f"GPU mismatch: visible GPU 0 is {pci}, check RETEST_GPU/RETEST_GPU_PCI")
    if not runtime['oob'] or runtime['oob'].startswith('127.'):
        raise RuntimeError('missing external UCCL IPv4')
    if (runtime['module_sha'] != info['build']['sha256'] or runtime['backend'] != cfg['backend']
            or runtime['queue_backend'] != 'fifo' or runtime['normal_max_inflight'] != 8
            or runtime['wire'] != (2 if cfg['backend'] == 'urma' else 0)
            or runtime['fence'] != (cfg['fence'] if info['rank'] == 1 else 'on')
            or ep.get_normal_fifo_retire() != 'ordered' or ep.get_num_proxy_threads() != 4):
        raise RuntimeError('module/backend/mode mismatch')
    if cfg['backend'] == 'verbs' and not ep.retest_native_fadd():
        raise RuntimeError('Selected verbs HCA unavailable or no native FADD; check HCA and atomic_cap')
    if cfg['backend'] == 'urma':
        lib = (Path(os.environ['URMA_LIBRARY_DIR']) / 'liburma.so').resolve()
        loaded = {Path(x).resolve() for x in runtime['loaded_libraries']
                  if Path(x).name.startswith('liburma.so')}
        if (loaded != {lib} or sha(lib) != info['build']['request']['sdk']['liburma.so']
                or ep.get_urma_normal_completion() != 'all' or ep.get_urma_normal_write_order() != 'relax'):
            raise RuntimeError(f'URMA library or mode mismatch: {loaded}, expected {lib}')
    if info['build']['request']['operators'] and not hasattr(ep.Buffer, 'retest_op'):
        raise RuntimeError('missing operator binding')
    ep.urma_phase_enable(False)
    print('RUNTIME_OK', pci, runtime['oob'], runtime['backend'], runtime['fence'])
    return torch, dist, runtime


def main(dest):
    faulthandler.enable()
    info = json.loads((dest / 'case.json').read_text())
    c, rank = info['case'], info['rank']
    torch, dist, runtime = load(info, dest)
    study = 'quiet' in c
    if study:
        import quiet_study
        ep = sys.modules['uccl.ep']
        guard = c['quiet'] == 'guard4'
        if (not info['build']['request']['quiet'] or
                not hasattr(ep, 'retest_quiet_clock') or (guard and c['backend'] != 'urma')):
            raise RuntimeError('invalid QUIET study build or backend')
        ep.retest_quiet_mode(guard, 0, 0)
    if info['action'] == 'check':
        (dest / 'passed.json').write_text('{"local_check":true}')
        return
    sys.path.insert(0, str(ROOT / 'ep/bench'))
    import utils
    from buffer import Buffer
    # Keep the old script's wildcard /dev/shm maintenance out of this job.
    utils.glob = types.SimpleNamespace(glob=lambda pattern: [])
    dist.init_process_group(backend='nccl', timeout=timedelta(seconds=240))
    torch.set_default_dtype(torch.bfloat16)
    torch.set_default_device('cuda:0')
    group = dist.new_group([0, 1])

    def gather(value):
        pair = [None, None]
        dist.all_gather_object(pair, value, group=group)
        return pair

    signature = (info['campaign'], info['index'], c, runtime['torch'],
                 info['build']['request']['sdk'], info['build']['request']['target'])
    peers = gather((signature, rank, runtime['oob']))
    if any(s != signature or r != i for i, (s, r, _) in enumerate(peers)) or peers[0][2] == peers[1][2]:
        raise RuntimeError(f'case, build, rank or address mismatch {peers}')
    print('PEER_OK', peers)
    utils.init_dist_under_torchrun = lambda *_: (rank, 2, group)
    records, routes = [], []

    def measure(fn, name, payload=0, direction='duplex', lanes=0, size=0, probe=False):
        active = sends(direction, rank)
        print('START', name, direction, lanes, size)
        # Reuse initialized events. Event creation during a short operator
        # would otherwise charge first-use host overhead to the GPU interval.
        start, end = (torch.cuda.Event(enable_timing=True) for _ in range(2))
        start.record()
        end.record()
        cache = None
        if c['suite'] == 'normal':
            cache = torch.empty(64_000_000, dtype=torch.int, device='cuda')
        torch.cuda.synchronize()
        dist.barrier()
        if active:
            for _ in range(c['warmups']):
                fn()
        if cache is not None:
            cache.zero_()
        torch.cuda.synchronize()
        dist.barrier()
        if probe:
            state = quiet_study.begin(torch, ep, guard, c['samples'])
        values = []
        for _ in range(c['samples']):
            # Pace both ends. No process-group barrier inside the event pair.
            dist.barrier()
            torch.cuda.synchronize()
            if active:
                start.record()
                fn()
                end.record()
                end.synchronize()
                values.append(start.elapsed_time(end) * 1000)
        pair = gather((values, payload if active else 0))
        row = dict(op=name, direction=direction, lanes=lanes, bytes=size,
                   us=[p[0] for p in pair], payload=[p[1] for p in pair])
        if probe:
            row['probe'] = gather(quiet_study.finish(torch, ep, guard, state))
            for item in row['probe']:
                quiet_study.stages(item, c['samples'], guard)
        summary = stats_row(row, c['samples'])
        records.append(row)
        with (dest / 'samples.jsonl').open('a') as f:
            f.write(json.dumps(row) + '\n')
        print('TIMING', json.dumps(summary))
        return summary['mean_us'] / 1e6

    if c['suite'] == 'normal':
        def record_route(idx, count):
            routes.extend(gather(dict(tokens=count, sha=hashlib.sha256(
                idx.detach().cpu().contiguous().numpy().tobytes()).hexdigest())))

        def timed(fn, names, *args, **kwargs):
            name, chunk = common.NORMAL_PLAN[(len(records)-1)//(2 if study else 1)]
            if names[0] != name.split('_')[0]:
                raise RuntimeError('unexpected Normal benchmark call')
            # Same logical byte formula as test_internode.py, includes local routing.
            payload = routes[rank]['tokens'] * 7168 * 2
            if name == 'dispatch_fp8':
                payload = payload * 33 // 64
            if study:
                quiet_study.validate_output(torch, ep, fn, guard)
            seconds = measure(fn, f'{name}_chunk{chunk}', payload)
            if study:
                measure(fn, f'{name}_chunk{chunk}_probe', payload, probe=True)
            return seconds, float('nan')  # compatibility field only, no notify measurement

        utils.bench = lambda fn: (measure(fn, 'layout'),)
        utils.bench_kineto = timed
        def console(*args, **kwargs):
            if not args or not str(args[0]).startswith('[tuning]'):
                print(*args, **kwargs)

        scope = dict(__name__='retest_normal', record_route=record_route, print=console)
        paired = c.get('normal_pair', False)
        if paired:
            import normal_pair

            def run_pair(*args):
                normal_pair.run(c, torch, dist, ep, utils, gather, dest, records, *args)

            scope['run_pair'] = run_pair
        exec(normal_source(study, paired), scope)
        args = types.SimpleNamespace(num_tokens=c['tokens'], hidden=7168, num_topk_groups=2,
                                     num_topk=8, num_experts=256, test_ll_compatibility=True,
                                     pressure_test_mode=0)
        # test_loop destroys the process group after correctness and timing.
        scope['test_loop'](0, 1, 2, args)
        if len(records) != (4 if paired else 5) or len(routes) != 2:
            raise RuntimeError('incomplete Normal case')
    else:
        # Same Normal Buffer and Proxy initialization as test_internode.
        from test_internode import compute_buffer_sizes
        buf = Buffer(group, *compute_buffer_sizes(24, 7168, 2), low_latency_mode=False,
                     num_qps_per_rank=128, explicitly_destroy=True)
        buf.validate_transport_mode(low_latency=False)
        if not buf.scratch.is_cuda or len(buf.proxies) != 4:
            raise RuntimeError('expected GPU scratch and 4 proxies')
        stream = torch.cuda.current_stream().cuda_stream
        for name, direction, lanes, size in op_plan(c):
            opcode = OPS.index(name)
            total = lanes * size
            if total:
                tx, rx = buf.scratch[:2*total].view(2, lanes, size).unbind(0)
                pattern = torch.arange(lanes, dtype=torch.int32, device='cuda').view(-1, 1)
                tx.copy_((pattern + 1 + rank * 64).to(torch.uint8).expand_as(tx))
                rx.zero_()
            torch.cuda.synchronize()
            before = buf.runtime.retest_counters()
            measure(lambda: buf.runtime.retest_op(opcode, lanes, size, stream),
                    name, total, direction, lanes, size)
            incoming = sends(direction, 1-rank)
            inc = c['warmups'] + c['samples'] if incoming and name in ('fadd', 'write_fadd') else 0
            expected = [v + (inc if i < lanes else 0) for i,v in enumerate(before)]
            if buf.runtime.retest_counters() != expected:
                raise RuntimeError(f'FADD counter mismatch {name} {direction} {lanes}')
            if total:
                want = (pattern + 1 + (1-rank)*64).to(torch.uint8) if incoming else torch.zeros_like(tx)
                if not torch.equal(rx, want.expand_as(rx)):
                    raise RuntimeError(f'WRITE payload mismatch {name} {direction} {lanes} {size}')
            dist.barrier()
        buf.destroy()
        dist.destroy_process_group()
    (dest / 'passed.json').write_text(json.dumps(dict(case=c, routes=routes, records=records)))
    print('CASE_OK')


if __name__ == '__main__':
    main(Path(sys.argv[1]))

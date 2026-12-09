"""Compare matched GPU WRITE and WRITE+FADD completion under bidirectional load."""

import argparse
import json
import math
from pathlib import Path
import re
from statistics import mean, median, pstdev
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'test/urma_mode_parity'))
from normal_notify_support import WRITE_GEOMETRIES, write_isolation_points
from phase_support import distribution
from summarize_same_kernel_gap import DEVICE_PLANS, KERNEL, LABEL, base, comparable, drift_pct, shared_signature


def read_run(node, backend, rank, repeat, identities, environments, device_plan='202c1-204c0'):
    case = node/'micro'
    setup = base.read(node/'setup.json')
    status = base.read(case/'status.json')
    if setup['error'] or status['rc'] or not status['checks'] or not all(status['checks'].values()):
        raise ValueError(f'incomplete or failed case: {node}')
    config = setup['fingerprint']
    request = base.read(case/'request.json')
    if (config['kernel'] != KERNEL or (config['threads'],config['warmups'],config['samples'],config['repeat']) != (4,20,50,repeat)
            or request['fingerprint'] != config or request['rank'] != rank):
        raise ValueError(f'wrong recipe: {node}')
    plan = base.read(case/'plan.json')
    expected = write_isolation_points(repeat)
    if plan['geometries'] != WRITE_GEOMETRIES or plan['points'] != expected:
        raise ValueError(f'wrong WRITE geometry or operation order: {node}')
    placement = base.read(node/'affinity.json')
    pair = base.read(case/'affinity_pair.json')
    if pair[str(rank)] != placement or request['placement'] != placement or len(set(placement['workers'])) != 4:
        raise ValueError(f'wrong CPU placement: {node}')
    host = base.read(node/'host.json')
    gpu = (case/'gpu_before.txt').read_text()
    versions = re.findall(r'(?:Kernel Mode Driver Version|MACA Version)\s*:\s*([^|\n]+)', gpu)
    path = base.read(case/f'{"urma" if backend=="urma" else "verbs"}_path.json')
    private_libraries = {}
    if backend == 'urma':
        runtime = base.read(case/'runtime.json')
        libs = runtime['selected_runtime_hashes']
        manifest = base.read(node/'build_manifest.json')
        private_libraries = config.get('libraries')
        if not private_libraries or private_libraries != base.read(node/'preflight.json').get('libraries'):
            raise ValueError(f'missing or inconsistent private UMDK manifest: {node}')
        expected_device = DEVICE_PLANS[device_plan][rank]
        fence = ('on','off')[rank]
        log = (case/'bench.log').read_text(errors='replace')
        if (config['suite'] != 'write-isolation' or config['device'] != expected_device
                or config.get('urma_device_plan','202c1-204c0') != device_plan
                or config['normal_fadd_fence_plan'] != 'peer-off' or runtime['notify_version'] != 1
                or runtime['normal_fadd_fence'] != fence or f'role=unknown fence={fence} order=strong' not in log
                or path['channels'] != 8 or path['write_order'] != 'relax' or path['atomic_order'] != 'strong'
                or path['normal_completion'] != 'all' or path['production_transport'] is not True):
            raise ValueError(f'wrong URMA path or fence: {node}')
        layouts = {row['label']:row for row in base.rows(case/'micro_layout_verified.jsonl')}
        for point in expected:
            geometry = point['geometry']
            layout = layouts[point['label']]
            if (layout['dropped'] or layout['modulus'] != 4096 or sum(w['count'] for w in layout['writes']) != 32
                    or any(any(w[k] != geometry[k] for k in ('bytes','src_mod','dst_mod')) for w in layout['writes'])):
                raise ValueError(f'wrong imported MVA layout: {node}')
    else:
        runtime = base.read(node/'runtime.json')
        libs = runtime['selected_library_hashes']
        manifest = base.read(node/'module_manifest.json')
        if (not config.get('isolation') or runtime['verbs_notify_version'] != 1 or path['registration'] != 'dmabuf'
                or path['lanes_per_thread'] != 8 or path['gid_index'] != config['gid_index']
                or path['notifications'] is not True or path['fadd_send_fence'] is not False):
            raise ValueError(f'wrong verbs path: {node}')
    if (path['control_memory'],path['atomic_return_memory']) != ('gpu','host'):
        raise ValueError(f'wrong atomic memory path: {node}')
    shared = (host['host'],host['boot_id'],runtime['torch'],libs['libmcruntime.so'],versions,placement)
    identity = (runtime['module_sha'],path,config['ifname'],config.get('hca'),config.get('device'),private_libraries)
    if (len(versions) != 2 or runtime['module_sha'] != manifest['module_sha'] or request['module_sha'] != runtime['module_sha']
            or environments.setdefault(rank,shared) != shared
            or identities.setdefault((backend,rank),identity) != identity):
        raise ValueError(f'module, boot, runtime or CPU placement changed: {node}')
    samples = base.rows(case/'micro_samples.jsonl')
    saved = {row['label']:row for row in base.rows(case/'micro_summary.jsonl')}
    labels = {p['label'] for p in expected}
    if len(samples) != 200 or {row['label'] for row in samples} != labels or set(saved) != labels:
        raise ValueError(f'missing raw points: {node}')
    results = {}
    for point in expected:
        label, size, op = point['label'], point['geometry']['bytes'], point['operation']
        records = [row for row in samples if row['label']==label]
        if [r['index'] for r in records] != list(range(50)) or [r['used'] for r in records] != [False]+[True]*49:
            raise ValueError(f'wrong warmup boundary: {node} {label}')
        values = []
        for r in records:
            if (r['operation'] != op or r.get('visible',r.get('gpu_observed')) is not False
                    or r['direction'] != 'bidir' or not r['send'] or not r['receive']
                    or r['bytes'] != size or r['write_bytes'] != 32*size or r['retired'] != r['cqes']
                    or r['cqes'] != (64 if op==2 else 32) or not 0<r['cq_span_ns']<=r['span_ns']
                    or not math.isfinite(r['us']) or r['us'] != r['span_ns']/1000):
                raise ValueError(f'invalid operation counts, geometry or timing: {node} {label}')
            if r['used']:values.append(r['cq_span_ns']/1000)
        if not saved[label]['validation']:
            raise ValueError(f'payload/counter validation missing: {node} {label}')
        results[label] = values
    return results


def read_dispatch_anchors(root, identities, environments, device_plan='202c1-204c0'):
    controls, common, local, paired = [], {}, {}, {}
    for backend, plan in (('rdma','verbs'), ('urma','peer-tail-off')):
        for phase in ('pre','post'):
            name = f'{backend}_dispatch_{phase}'
            samples = []
            for rank in (0,1):
                data = base.case_data(root/name, rank, False, reference_events='paced')
                identity = comparable(data, name, plan, rank, device_plan)
                module_sha, _, ifname, hca, device, private_libraries = identities[backend,rank]
                host, boot, torch, maca, versions, _ = environments[rank]
                if (data['runtime']['module_sha'] != module_sha
                        or (identity['host'],identity['boot'],identity['torch']) != (host,boot,torch)
                        or identity['maca'].get('libmcruntime.so') != maca
                        or identity['gpu_versions'] != [version.strip() for version in versions]
                        or (backend == 'urma' and identity['libraries'] != private_libraries)
                        or (identity['ifname'],identity.get('hca'),identity.get('device')) != (ifname,hca,device)):
                    raise ValueError(f'Dispatch and WRITE micro environment differs: {name}, rank {rank}')
                signature = shared_signature(identity)
                if (local.setdefault((backend,rank),identity) != identity
                        or common.setdefault(rank,signature) != signature):
                    raise ValueError(f'Dispatch anchor configuration changed: {name}, rank {rank}')
                raw = base.rows(data['case']/'api_samples.jsonl')
                samples.append({row['index']:row['us'] for row in raw if row['label']==LABEL and row['used']})
            if any(set(values)!=set(range(1,10)) for values in samples):
                raise ValueError(f'expected nine paired BF16 anchor samples: {name}')
            for node, values in (('202',list(samples[0].values())), ('204',list(samples[1].values())),
                                 ('paired_max',[max(samples[0][i],samples[1][i]) for i in range(1,10)])):
                if not all(math.isfinite(value) and value>0 for value in values):
                    raise ValueError(f'invalid Dispatch anchor timings: {name}/{node}')
                avg = mean(values)
                controls.append(dict(backend=backend,phase=phase,node=node,mean_us=avg,cv_pct=pstdev(values)/avg*100))
                if node=='paired_max':
                    paired[backend,phase] = avg
    drift = max(drift_pct(paired[b,'pre'],paired[b,'post']) for b in ('rdma','urma'))
    pre, post = (paired['urma',p]-paired['rdma',p] for p in ('pre','post'))
    gap_shift = post-pre
    max_cv = max(row['cv_pct'] for row in controls)
    return controls, dict(pre_gap_us=pre,post_gap_us=post,mean_gap_us=mean((pre,post)),gap_shift_us=gap_shift,
        max_cv_pct=max_cv,max_repeat_drift_pct=drift,stable=max_cv<=5 and drift<=3 and abs(gap_shift)<=100,
        positive_gap_in_both=pre>0 and post>0)


def summarize(root, output, require_dispatch_anchor=False, device_plan='202c1-204c0'):
    identities, environments, stats = {}, {}, {}
    runs = []
    for backend in ('rdma','urma'):
        for repeat in (1,2,3):
            results = [read_run(root/f'{backend}_r{repeat}'/f'node{rank}', backend, rank, repeat, identities, environments, device_plan)
                       for rank in (0,1)]
            for point in write_isolation_points(repeat):
                label, size = point['label'], point['geometry']['bytes']
                a,b = (result[label] for result in results)
                for node, values in (('202',a),('204',b),('paired_max',list(map(max,a,b)))):
                    row = distribution(values)
                    runs.append(dict(backend=backend,repeat=repeat,node=node,label=label,bytes=size,
                                     operation=point['operation'],tx_GBps=32*size/row['median_us']/1000,**row))
                    if node == 'paired_max':
                        stats[backend,repeat,size,point['operation']] = row['median_us']
    comparison = []
    for repeat in (1,2,3):
        for g in WRITE_GEOMETRIES:
            size = g['bytes']
            r0,r2,u0,u2 = (stats[b,repeat,size,op] for b in ('rdma','urma') for op in (0,2))
            comparison.append(dict(repeat=repeat,bytes=size,rdma_write_us=r0,urma_write_us=u0,
                write_gap_us=u0-r0,rdma_write_fadd_us=r2,urma_write_fadd_us=u2,mixed_gap_us=u2-r2,
                added_fadd_gap_us=(u2-u0)-(r2-r0)))
    cell_medians = [[stats[b,repeat,g['bytes'],op] for repeat in (1,2,3)]
                    for b in ('rdma','urma') for g in WRITE_GEOMETRIES for op in (0,2)]
    drift = max((max(v)-min(v))/median(v)*100 for v in cell_medians)
    anchor_controls, anchor = [], None
    if require_dispatch_anchor or any(root.glob('*_dispatch_*')):
        anchor_controls, anchor = read_dispatch_anchors(root, identities, environments, device_plan)
    output.mkdir(parents=True, exist_ok=False)
    base.write(output/'runs.csv',runs)
    base.write(output/'comparison.csv',comparison)
    if anchor is not None:
        base.write(output/'dispatch_anchors.csv',anchor_controls)
    (output/'decision.json').write_text(json.dumps(dict(max_repeat_span_pct=drift,stable=drift<=5,
        urma_device_plan=device_plan,
        dispatch_anchor=anchor,
        stable_positive_dispatch_gap=bool(anchor and anchor['stable'] and anchor['positive_gap_in_both']),
        note='CPU submission-to-CQ-drain spans, with TCP coordination and GPU validation outside timing. '
             'The paired maximum uses local durations. The test excludes the Dispatch GPU kernels and head feedback, '
             'so the gap does not measure an additive part of Normal Dispatch.'),indent=2)+'\n')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--require-dispatch-anchor',action='store_true')
    parser.add_argument('--urma-device-plan', choices=DEVICE_PLANS, default='202c1-204c0')
    args = parser.parse_args()
    summarize(args.root,args.output,args.require_dispatch_anchor,args.urma_device_plan)

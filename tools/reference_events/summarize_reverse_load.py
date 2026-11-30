"""Compare native Normal Dispatch with full and half reverse payload load."""

import argparse
import json
from pathlib import Path
from statistics import mean, pstdev

from summarize_same_kernel_gap import KERNEL, LABEL, base, shared_signature

BACKENDS = {'rdma': 'verbs', 'urma': 'urma'}
PHASES = ('pre', 'half', 'post')
RELIEF_PHASES = ('pre', 'half', 'local', 'post')
PREFIX = 'NORMAL_REVERSE_LOAD '


def routing(case, rank, phase, matched_relief=False):
    tag = {'half': 'half_reverse', 'local': 'half_local_204'}.get(phase, 'both')
    records = [json.loads(line[len(PREFIX):]) for line in (case/'bench.log').read_text(errors='replace').splitlines()
               if line.startswith(PREFIX)]
    if len(records)!=1:
        raise ValueError('expected one recorded Normal routing input')
    row = records[0]
    if (row['load']!=tag or row['rank']!=rank or not 0<row['remote_before']<=4096
            or not 0<row['local']<=4096 or not 0<=row['eligible']<=min(row['remote_before'],row['local'])):
        raise ValueError('invalid Normal routing counters')
    remote_drop = row['eligible']//2 if phase=='half' and rank==0 else 0
    local_drop = row['eligible']//2 if phase=='local' and rank==1 else 0
    if row['remote_after']!=row['remote_before']-remote_drop:
        raise ValueError('unexpected remote token count')
    if (matched_relief or 'local_after' in row) and row['local_after'] != row['local'] - local_drop:
        raise ValueError('unexpected local token count')
    if phase=='half' and rank==0 and not 0.4<=row['remote_after']/row['remote_before']<=0.6:
        raise ValueError('reverse payload was not approximately halved')
    if phase=='local' and rank==1 and not 0.4<=row['local_after']/row['local']<=0.6:
        raise ValueError('204 local payload was not approximately halved')
    if (row['active_sha']!=row['original_sha'])!=bool(remote_drop or local_drop):
        raise ValueError('routing fingerprint and workload intervention disagree')
    return row


def timings(backend, node, phases):
    pre, half, post = (mean(phases[p]) for p in PHASES)
    baseline = (pre+post)/2
    drift = 100*(post-pre)/baseline
    cv = max(100*pstdev(v)/mean(v) for v in phases.values())
    row = dict(backend=backend,node=node,pre_us=pre,half_us=half,post_us=post,full_mean_us=baseline,
        half_minus_full_us=half-baseline,baseline_drift_pct=drift,max_cv_pct=cv,
        stable=abs(drift)<=5 and cv<=5)
    if 'local' in phases:
        row['local_us'] = mean(phases['local'])
        row['local_minus_full_us'] = row['local_us'] - baseline
    return row


def summarize(root, output, matched_relief=False, urma_root=None, *, payload_width=None, payload_identities=None):
    signatures, full_routes, active_routes = {}, {}, {}
    controls, geometry = [], []
    phases = RELIEF_PHASES if matched_relief else PHASES
    for prefix,backend in BACKENDS.items():
        backend_root = urma_root if prefix=='urma' and urma_root is not None else root
        samples = {}
        for rank in (0,1):
            local = None
            for phase in phases:
                name = f'{prefix}_short_{phase}' if payload_width==3584 else f'{prefix}_{phase}'
                data = base.case_data(backend_root/name,rank,False,reference_events='paced',
                                      allow_recorded_benchmark_sha=urma_root is not None,
                                      normal_hidden=payload_width or 7168)
                ident = data['identity']
                if (data['c']['job']!=name or ident['kernel']!=KERNEL or ident['backend']!=backend
                        or ident['reference_profile']!='legacy' or ident['normal_window_plan']!='default'
                        or ident['normal_retire_plan']!='ordered'):
                    raise ValueError(f'wrong runtime for {name}, rank {rank}')
                if backend=='urma' and (ident['normal_fadd_fence_plan']!='peer-tail-off'
                        or ident['normal_submit_schedule']!='lane-mixed'):
                    raise ValueError('expected URMA with only 204 tail-off')
                if backend=='verbs' and not base.read(data['case']/'status.json')['checks'].get('dmabuf'):
                    raise ValueError('GPU DMA-BUF not verified')
                current = (ident,data['runtime']['module_sha'])
                if local is not None and current!=local:
                    raise ValueError('source, module, runtime or boot changed')
                local = current
                if payload_identities is not None:
                    if current != payload_identities.setdefault((backend,rank),current):
                        raise ValueError(f'payload widths used different modules or environments: {backend} rank {rank}')
                    shape_line = f'[config] num_tokens=4096, hidden={payload_width}, num_topk_groups=2, num_topk=8'
                    if shape_line not in (data['case']/'bench.log').read_text(errors='replace').splitlines():
                        raise ValueError(f'bench did not report the planned hidden width: {name} rank {rank}')
                shared = shared_signature(ident)
                expected = signatures.setdefault(rank,shared)
                if expected != shared:
                    keys = ', '.join(sorted(key for key in shared if shared[key] != expected[key]))
                    raise ValueError(f'cross-backend identity differs for rank {rank}: {keys}')
                row = routing(data['case'],rank,phase,matched_relief)
                route = {k:row[k] for k in ('original_sha','remote_before','local','eligible')}
                if full_routes.setdefault(rank,route)!=route:
                    raise ValueError('unmodified routing differs across rounds or backends')
                if active_routes.setdefault((rank,phase),row)!=row:
                    raise ValueError('actual routing differs across backends')
                geometry.append(dict(backend=backend,phase=phase,**row))
                samples[rank,phase] = {r['index']:r['us'] for r in base.rows(data['case']/'api_samples.jsonl')
                                       if r['label']==LABEL and r['used']}
            controls.append(timings(backend,rank,{p:list(samples[rank,p].values()) for p in phases}))
        controls.append(timings(backend,'paired_max',
            {p:[max(samples[0,p][i],samples[1,p][i]) for i in range(1,10)] for p in phases}))

    comparisons = []
    for node in (0,1,'paired_max'):
        r,u = (next(row for row in controls if row['backend']==backend and row['node']==node)
               for backend in ('verbs','urma'))
        full_gap, half_gap = (u[key]-r[key] for key in ('full_mean_us','half_us'))
        comparisons.append(dict(node=node,full_gap_us=full_gap,half_gap_us=half_gap,reduced_gap_us=full_gap-half_gap,
                                full_pre_gap_us=u['pre_us']-r['pre_us'],full_post_gap_us=u['post_us']-r['post_us']))
        if matched_relief:
            local_gap = u['local_us'] - r['local_us']
            comparisons[-1].update(local_gap_us=local_gap, locally_reduced_gap_us=full_gap-local_gap,
                                   local_minus_half_gap_us=local_gap-half_gap)
    decision = dict(controls_stable=all(row['stable'] for row in controls),paired_max=comparisons[-1],
        note='Each rank keeps its local routing. Only 202-to-204 payload routes are reduced. '
             'The counterfactual changes receiver work on 204 and any contention or feedback it causes. '
             'Gap change is workload sensitivity, not a measured device-stage cost or a production improvement.')
    if matched_relief:
        remote = active_routes[0,'half']
        local = active_routes[1,'local']
        remote_drop = remote['remote_before'] - remote['remote_after']
        local_drop = local['local'] - local['local_after']
        if abs(remote_drop-local_drop) > 0.01*remote_drop:
            raise ValueError('204 local and remote output reductions differ by more than 1%')
        drift = max(abs(row['post_us']-row['pre_us']) for row in controls)
        cv = max(row['max_cv_pct'] for row in controls)
        gap = comparisons[-1]
        decision.update(
            remote_tokens_removed=remote_drop, local_tokens_removed=local_drop,
            max_control_drift_us=drift, max_cv_pct=cv,
            controls_stable=drift<=100 and cv<=2,
            reverse_signal_reproduced=(gap['full_gap_us']>=400 and gap['reduced_gap_us']>=350),
            note='Both interventions reduce output workload at 204 by a similar token count. '
            'The local intervention preserves remote routing in both directions. It also changes local GPU packing '
            'and local forwarding. The difference is workload sensitivity, not a measured device-stage duration.')
    output.mkdir(parents=True,exist_ok=False)
    for name,rows in [('controls',controls),('routing',geometry),('comparison',comparisons)]:
        base.write(output/f'{name}.csv',rows)
    (output/'decision.json').write_text(json.dumps(decision,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(decision,indent=2))
    return decision, geometry, controls


def summarize_payload(root, output):
    identities = {}
    full, full_routes, full_controls = summarize(root, output/'hidden7168', payload_width=7168,
                                                 payload_identities=identities)
    short, short_routes, short_controls = summarize(root, output/'hidden3584', payload_width=3584,
                                                    payload_identities=identities)
    if full_routes != short_routes:
        raise ValueError('routing or actual token counts changed with BF16 hidden width')
    rows = []
    for width, result, controls in ((7168,full,full_controls), (3584,short,short_controls)):
        rows.append(dict(hidden=width, **result['paired_max'],
                         max_cv_pct=max(row['max_cv_pct'] for row in controls),
                         max_drift_us=max(abs(row['post_us']-row['pre_us']) for row in controls)))
    full_pair, short_pair = rows
    decision = dict(
        controls_stable=all(row['max_cv_pct']<=2 and row['max_drift_us']<=100 for row in rows),
        wide_reverse_signal_reproduced=(full_pair['full_gap_us']>=400 and full_pair['reduced_gap_us']>=350),
        wide_minus_narrow_relief_us=full_pair['reduced_gap_us']-short_pair['reduced_gap_us'],
        note='Both widths use BF16 with identical routes and chunk32. Width changes WRITE size and GPU memory traffic '
             'for both directions. The reverse-load interaction still includes GPU memory access, transport and completion.')
    base.write(output/'payload_interaction.csv',rows)
    (output/'decision.json').write_text(json.dumps(decision,indent=2)+'\n',encoding='utf-8')
    print(json.dumps(decision,indent=2))


if __name__=='__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--root',type=Path,required=True)
    p.add_argument('--output',type=Path,required=True)
    studies=p.add_mutually_exclusive_group()
    studies.add_argument('--matched-relief',action='store_true')
    studies.add_argument('--payload-width-contrast',action='store_true')
    p.add_argument('--urma-root',type=Path,help='separate URMA archive from a resumed matched-relief campaign')
    args = p.parse_args()
    if args.urma_root is not None and not args.matched_relief:
        p.error('--urma-root requires --matched-relief')
    if args.payload_width_contrast:
        summarize_payload(args.root,args.output)
    else:
        summarize(args.root,args.output,args.matched_relief,args.urma_root)

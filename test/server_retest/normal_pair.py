"""Time cached Dispatch -> optional FP8 decode -> Combine, and check every result."""
import json
import math
import statistics as st

from metrics import write_csv

CASES = [('bf16', 12), ('bf16', 16), ('fp8', 12), ('fp8', 16)]


def run(c, torch, dist, ep, utils, gather, dest, records, buffer, x, mask,
        per_rank, per_rdma_rank, per_expert, sms, nvl_size, rdma_size):
    guard = c['quiet'] == 'guard4'
    dispatch_cfg = ep.Config(sms, 4, nvl_size, 32, rdma_size)
    copies = mask.sum(dim=1).unsqueeze(1).float()
    if not ((copies >= 1) & (copies <= 2)).all().item():
        raise RuntimeError('unexpected routing multiplicity')

    def packed(tensor):
        data, scales = utils.per_token_cast_to_fp8(tensor)
        return data, scales.T.contiguous().T

    def decode(value):
        return utils.per_token_cast_back(*value) if isinstance(value, tuple) else value

    def payload(value):
        parts = value if isinstance(value, tuple) else (value,)
        return tuple(t.contiguous().view(torch.uint8) for t in parts)

    def dispatch(value, handle=None):
        if handle is None:
            return buffer.dispatch(x=value, config=dispatch_cfg,
                num_tokens_per_rank=per_rank, num_tokens_per_rdma_rank=per_rdma_rank,
                num_tokens_per_expert=per_expert, is_token_in_rank=mask)
        return buffer.dispatch(x=value, config=dispatch_cfg, handle=handle)

    def measure(precision, chunk):
        print('PAIR_START', precision, chunk, c['quiet'], flush=True)
        combine_cfg = ep.Config(sms, 4, nvl_size, chunk, rdma_size)
        # Alternate signs and magnitudes to expose stale payloads and stale FP8
        # scales. Packing and the independent routing oracle are outside timing.
        inputs = [x, -x, x*0.5]
        if precision == 'fp8':
            inputs = [packed(v) for v in inputs]
        oracle = [(decode(v).float()*copies).to(torch.bfloat16) for v in inputs]
        torch.cuda.synchronize()
        ep.retest_quiet_mode(False, 0, 0)
        # Seed the handle with this shape/config, never take the (None) handle
        # returned by cached dispatch. Keep pristine references on the GPU.
        _, _, _, _, handle, _ = dispatch(inputs[0])
        refs = [tuple(t.clone() for t in payload(dispatch(v, handle)[0])) for v in inputs]
        torch.cuda.synchronize()
        ep.retest_quiet_mode(guard, 0, 0)

        def step(i, events=None):
            v = inputs[i % len(inputs)]
            if events:
                events[0].record()
            recv = dispatch(v, handle)[0]
            if events:
                events[1].record()
            bf = decode(recv)
            if events and precision == 'fp8':
                events[2].record()
            result = buffer.combine(x=bf, handle=handle, config=combine_cfg)[0]
            if events:
                events[-1].record()
            return recv, result

        def verify(i, output, phase):
            j = i % len(inputs)
            actual = payload(output[0])
            if len(actual) != len(refs[j]) or any(
                    not torch.equal(t, ref) for t, ref in zip(actual, refs[j])):
                raise RuntimeError(f'{phase} {i}: Dispatch payload/scales differ from stock')
            if not torch.equal(output[1], oracle[j]):
                raise RuntimeError(f'{phase} {i}: Combine differs from decoded input times route count')

        # Check the live CUDA path once, with a probe only on a preflight pair.
        probe = torch.full((1, 6), -1, dtype=torch.int64, device='cuda')
        torch.cuda.synchronize()
        ep.retest_quiet_mode(guard, probe.data_ptr(), 1)
        output = step(0)
        torch.cuda.synchronize()
        used = ep.retest_quiet_mode(guard, 0, 0)
        if used != 1 or probe[0, 4:].tolist() != [32, int(guard)]:
            raise RuntimeError('cached Dispatch mode or FIFO count mismatch')
        verify(0, output, 'preflight')
        del output
        # Queue adjacent pairs without host synchronization or dist barriers
        # between calls. Keep every output alive for verification afterwards.
        burst = 6
        for base in range(0, 2*burst, burst):
            results = [step(i) for i in range(base, base+burst)]
            torch.cuda.synchronize()
            for i, output in enumerate(results, base):
                verify(i, output, 'burst')
            del results, output

        events = [torch.cuda.Event(enable_timing=True)
                  for _ in range(4 if precision == 'fp8' else 3)]
        for event in events:
            event.record()
        dist.barrier()
        for i in range(c['warmups']):
            step(i)
        torch.cuda.synchronize()
        samples = []
        for i in range(c['samples']):
            dist.barrier()
            torch.cuda.synchronize()
            output = step(i, events)
            events[-1].synchronize()
            samples.append(dict(
                dispatch_us=events[0].elapsed_time(events[1])*1000,
                decode_us=events[1].elapsed_time(events[2])*1000 if precision=='fp8' else 0,
                combine_us=events[-2].elapsed_time(events[-1])*1000,
                total_us=events[0].elapsed_time(events[-1])*1000))
            verify(i, output, 'measured')
            del output
        return dict(precision=precision, chunk=chunk, nodes=gather(dict(
            samples=samples, guard=guard, checked=len(samples), burst_checked=2*burst)))

    for precision, chunk in CASES:
        row = measure(precision, chunk)
        print('PAIR_OK', reduce_row(row, c), flush=True)
        with (dest/'samples.jsonl').open('a') as f:
            f.write(json.dumps(row)+'\n')
        records.append(row)


def reduce_row(row, c):
    n = c['samples']
    nodes = row['nodes']
    fp8 = row['precision'] == 'fp8'
    if len(nodes) != 2 or (row['precision'],row['chunk']) not in CASES:
        raise ValueError('bad pair shape')
    for node in nodes:
        if (node['guard'] != (c['quiet']=='guard4') or node['checked'] != n or
                node['burst_checked'] != 12 or len(node['samples']) != n):
            raise ValueError('missing checks, wrong mode or incomplete samples')
        for r in node['samples']:
            d, x, b, t = (r[k] for k in ('dispatch_us','decode_us','combine_us','total_us'))
            if (not all(math.isfinite(v) and v > 0 for v in (d,b,t)) or
                    not math.isfinite(x) or (x <= 0 if fp8 else x != 0) or
                    not math.isclose(d+x+b,t,rel_tol=1e-4,abs_tol=2)):
                raise ValueError('invalid or inconsistent CUDA event times')
    # Select the slower end by its total, preserving that same end's segments.
    pairs = list(zip(*(node['samples'][1:] for node in nodes)))
    slow = [max(pair, key=lambda r:r['total_us']) for pair in pairs]
    total = [r['total_us'] for r in slow]
    dc = [max(r['dispatch_us']+r['combine_us'] for r in pair) for pair in pairs]
    return dict(tokens=c['tokens'], precision=row['precision'], combine_chunk=row['chunk'],
                repeat=c['repeat'], mode=c['backend']+'/'+c['quiet'], used=n-1,
                total_us=st.mean(total), dc_us=st.mean(dc),
                p50_us=st.median(total), p95_us=sorted(total)[math.ceil(.95*len(total))-1],
                cv_pct=100*st.pstdev(total)/st.mean(total),
                **{k:st.mean(r[k] for r in slow) for k in ('dispatch_us','decode_us','combine_us')})


def report(root):
    rows, groups, routes = [], {}, {}
    for path in sorted(root.glob('case*/passed.json')):
        data = json.loads(path.read_text())
        c = data['case']
        if len(data['routes']) != 2 or routes.setdefault(c['tokens'], data['routes']) != data['routes']:
            raise ValueError('routing differs between cases')
        if [(r['precision'],r['chunk']) for r in data['records']] != CASES:
            raise ValueError('missing Normal pairs')
        for item in data['records']:
            row = reduce_row(item, c)
            rows.append(row)
            key = (c['tokens'], row['precision'], row['combine_chunk'])
            variants = groups.setdefault(key, {}).setdefault(row['mode'], {})
            if c['repeat'] in variants:
                raise ValueError('duplicate round')
            variants[c['repeat']] = row
    write_csv(root/'pair_rounds.csv', rows)
    comparisons = []
    for (tokens, precision, chunk), modes in groups.items():
        for base, target in [('verbs/stock','urma/stock'), ('urma/stock','urma/guard4'),
                             ('verbs/stock','urma/guard4')]:
            if base not in modes or target not in modes:
                continue
            a, b = modes[base], modes[target]
            common = sorted(a.keys() & b.keys())
            if not common:
                continue
            for metric in (['total_us','dc_us'] if precision=='fp8' else ['total_us']):
                x = st.mean(a[i][metric] for i in common)
                y = st.mean(b[i][metric] for i in common)
                diff = [b[i][metric]-a[i][metric] for i in common]
                comparisons.append(dict(tokens=tokens, precision=precision, combine_chunk=chunk,
                    metric=metric, baseline=base, target=target, rounds=len(common),
                    faster_rounds=sum(v<0 for v in diff), base_us=x, target_us=y,
                    delta_us=y-x, delta_pct=100*(y/x-1), min_delta_us=min(diff), max_delta_us=max(diff)))
    if comparisons:
        write_csv(root/'pair_summary.csv', comparisons)

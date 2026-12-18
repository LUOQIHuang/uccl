"""Cached Normal Dispatch. Keep event-only totals separate from diagnostic passes."""
import json
import math
import statistics as st

from metrics import stats_row, write_csv


def validate_output(torch, ep, fn, guard):
    # Only compare the payload from the same handle/config. Byte comparison also
    # covers FP8 storage on builds without torch.equal for float8.
    def payload():
        result = fn()[0]
        tensors = result if isinstance(result, tuple) else (result,)
        return [v.contiguous().view(torch.uint8).clone() for v in tensors]

    torch.cuda.synchronize()
    ep.retest_quiet_mode(False, 0, 0)
    reference = payload()
    torch.cuda.synchronize()
    ep.retest_quiet_mode(guard, 0, 0)
    for _ in range(2):
        actual = payload()
        if len(actual) != len(reference) or any(
                not torch.equal(x, y) for x, y in zip(reference, actual)):
            raise RuntimeError('cached Dispatch payload differs from same-backend stock')


def calibrate(torch, ep):
    # Event time on the same stream brackets a ~2M tick warp-local spin.
    buf = torch.empty(1, device='cuda', dtype=torch.int64)
    stream = torch.cuda.current_stream().cuda_stream
    start, end = (torch.cuda.Event(enable_timing=True) for _ in range(2))
    rates = []
    for _ in range(6):
        start.record()
        ep.retest_quiet_clock(buf.data_ptr(), stream)
        end.record()
        end.synchronize()
        us = start.elapsed_time(end)*1000
        ticks = buf.item()
        if not math.isfinite(us) or us <= 0 or ticks < 2000000:
            raise RuntimeError('clock64 calibration failed')
        rates.append(ticks/us)
    return rates[1:]


def begin(torch, ep, guard, count):
    rates = calibrate(torch, ep)
    trace = torch.full((count, 6), -1, device='cuda', dtype=torch.int64)
    torch.cuda.synchronize()
    ep.retest_quiet_mode(guard, trace.data_ptr(), count)
    return trace, rates


def finish(torch, ep, guard, state):
    trace, before = state
    torch.cuda.synchronize()
    if ep.retest_quiet_mode(guard, 0, 0) != len(trace):
        raise RuntimeError('expected one cached_notify per measured dispatch')
    after = calibrate(torch, ep)
    return dict(before=before, after=after, ticks=trace.cpu().tolist())


def stages(probe, count, guard):
    a, b = probe['before'], probe['after']
    if len(a) != 5 or len(b) != 5 or not all(math.isfinite(v) and v > 0 for v in a+b):
        raise ValueError('invalid calibration')
    rate = st.median(a+b)
    # Flag clock instability without discarding the uninstrumented experiment.
    drift = 100 * (max(a+b)-min(a+b))/rate
    raw = probe['ticks']
    if len(raw) != count or any(len(x) != 6 or x[4:] != [32, int(guard)] or
            min(x[1:4]) <= 0 or (x[0] <= 0 if guard else x[0] != 0)
            for x in raw):
        raise ValueError('invalid GPU stamps, channel count or QUIET mode')
    gate, drain, first, rest = [st.mean(col)/rate for col in zip(*raw[1:])][:4]
    return dict(clock_ticks_per_us=rate, clock_spread_pct=drift,
                guard_us=gate, quiet_drain_us=drain, quiet_total_us=gate+drain,
                to_barrier1_us=first, to_barrier2_us=rest,
                through_barrier2_us=gate+drain+first+rest)


def report(root):
    rows, routes, pairs = [], {}, {}
    for path in sorted(root.glob('case*/passed.json')):
        data = json.loads(path.read_text())
        c = data['case']
        t, n = c['tokens'], c['samples']
        if routes.setdefault(t, data['routes']) != data['routes']:
            raise ValueError('routing differs across quiet cases')
        records = {item['op']:item for item in data['records']}
        mode = c['backend'] + '/' + c['quiet']
        for op in ('dispatch_fp8_chunk32', 'dispatch_bf16_chunk32'):
            clean = stats_row(records[op], n)
            trace = records[op+'_probe']
            probed = stats_row(trace, n)
            key = (t, op, c['repeat'])
            pair = pairs.setdefault(key, {})
            if mode in pair or len(trace['probe']) != 2:
                raise ValueError('duplicate case or missing peer probe')
            pair[mode] = clean['mean_us']
            for rank, probe in enumerate(trace['probe']):
                stage = stages(probe, n, c['quiet']=='guard4')
                field = f'rank{rank}_mean_us'
                impact = 100*(probed[field]/clean[field]-1)
                rows.append(dict(tokens=t, op=op, repeat=c['repeat'], mode=mode, rank=rank,
                                 used=n-1, paired_clean_us=clean['mean_us'],
                                 rank_clean_us=clean[field], rank_probe_us=probed[field],
                                 probe_delta_pct=impact, **stage,
                                 inspect_timing=stage['clock_spread_pct']>5 or abs(impact)>3))
    write_csv(root/'quiet_stages.csv', rows)
    comparisons = []
    for (t, op, repeat), pair in pairs.items():
        for base, target in [('verbs/stock','urma/stock'), ('urma/stock','urma/guard4'),
                             ('verbs/stock','urma/guard4')]:
            if base in pair and target in pair:
                a, b = pair[base], pair[target]
                comparisons.append(dict(tokens=t, op=op, repeat=repeat, baseline=base,
                    target=target, base_us=a, target_us=b, delta_us=b-a, delta_pct=100*(b/a-1)))
    if comparisons:
        write_csv(root/'quiet_comparison.csv', comparisons)
        groups = {}
        for row in comparisons:
            key = tuple(row[k] for k in ('tokens','op','baseline','target'))
            groups.setdefault(key, []).append(row)
        summary = []
        for (t, op, base, target), group in groups.items():
            a, b = (st.mean(r[k] for r in group) for k in ('base_us','target_us'))
            deltas = [r['delta_us'] for r in group]
            summary.append(dict(tokens=t, op=op, baseline=base, target=target,
                                repeats=len(group), faster_rounds=sum(v<0 for v in deltas),
                                base_us=a, target_us=b, delta_us=b-a, delta_pct=100*(b/a-1),
                                min_delta_us=min(deltas), max_delta_us=max(deltas)))
        write_csv(root/'quiet_summary.csv', summary)
        for row in summary:
            print('QUIET_RESULT', json.dumps(row))

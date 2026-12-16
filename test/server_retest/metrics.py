"""Offline checks and reduction, no dependency on torch or a GPU."""
import csv
import json
import math
import statistics as stats


def op_plan(c):
    yield 'quiet', 'duplex', 1, 0
    yield 'barrier', 'duplex', 1, 0
    for direction in c['directions']:
        for lanes in (1, 32):
            yield 'marker', direction, lanes, 0
            yield 'fadd', direction, lanes, 0
            for size in c['sizes']:
                yield 'write', direction, lanes, size
                yield 'write_fadd', direction, lanes, size


def sends(direction, rank):
    return direction in ('duplex', f'{rank}to{1-rank}')


def stats_row(record, count):
    times = []
    fields = {}
    if len(record['us']) != 2 or len(record['payload']) != 2:
        raise ValueError('two node records required')
    for rank, values in enumerate(record['us']):
        if not sends(record['direction'], rank):
            if values:
                raise ValueError('passive endpoint reported send latency')
            continue
        if len(values) != count or not all(math.isfinite(v) and v > 0 for v in values):
            raise ValueError('invalid or incomplete samples')
        times.append(values[1:])
        fields[f'rank{rank}_mean_us'] = stats.mean(values[1:])
        if record['payload'][rank]:
            fields[f'rank{rank}_GBps'] = record['payload'][rank] / stats.mean(values[1:]) / 1000
    paired = [max(pair) for pair in zip(*times)]
    mean = stats.mean(paired)
    if record['op'] in ('write', 'fadd', 'write_fadd'):
        fields['batch_items_per_second'] = record['lanes'] * 1e6 / mean
    return dict(op=record['op'], direction=record['direction'], lanes=record['lanes'],
                write_bytes=record['bytes'], used=len(paired), mean_us=mean,
                p50_us=stats.median(paired), p95_us=sorted(paired)[math.ceil(.95*len(paired))-1],
                cv_pct=100*stats.pstdev(paired)/mean, **fields)


def write_csv(path, rows):
    with path.open('w', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=list(dict.fromkeys(k for row in rows for k in row)))
        writer.writeheader()
        writer.writerows(rows)


def report(root):
    rows = []
    groups = {}
    routes = {}
    for path in sorted(root.glob('case*/passed.json')):
        data = json.loads(path.read_text())
        c = data['case']
        if c['tokens']:
            previous = routes.setdefault(c['tokens'], data['routes'])
            if previous != data['routes']:
                raise ValueError('routing differs across matched cases')
        for item in data['records']:
            r = stats_row(item, c['samples'])
            key = dict(backend=c['backend'], fence=c['fence'] if c['backend']=='urma' else 'n/a',
                       tokens=c['tokens'],
                       **{k:r[k] for k in ('op','direction','lanes','write_bytes')})
            rows.append(dict(**key, repeat=c['repeat'], **{k:v for k,v in r.items() if k not in key}))
            groups.setdefault(tuple(key.items()), []).append(r)
    write_csv(root / 'rounds.csv', rows)
    summary = []
    for key, batch in groups.items():
        means = [r['mean_us'] for r in batch]
        summary.append(dict(key, repeats=len(batch), mean_us=stats.mean(means),
                            median_of_means_us=stats.median(means), min_mean_us=min(means),
                            max_mean_us=max(means), max_cv_pct=max(r['cv_pct'] for r in batch),
                            **{k:stats.mean(r[k] for r in batch)
                               for k in batch[0] if k.endswith(('_GBps','_per_second'))}))
    write_csv(root / 'summary.csv', summary)
    reference = {}
    for row in summary:
        features = tuple(row[k] for k in ('op','tokens','direction','lanes','write_bytes'))
        reference.setdefault(features, {})[row['backend'], row['fence']] = row
    comparisons = []
    for variants in reference.values():
        for a, b in [(('verbs','n/a'), ('urma','on')), (('verbs','n/a'), ('urma','tail-off')),
                     (('urma','on'), ('urma','tail-off'))]:
            if a not in variants or b not in variants:
                continue
            x, y = variants[a], variants[b]
            if x['repeats'] != y['repeats']:
                continue
            comparisons.append(dict(op=x['op'], tokens=x['tokens'], direction=x['direction'],
                                     lanes=x['lanes'], write_bytes=x['write_bytes'],
                                     repeats=x['repeats'], baseline='/'.join(a), target='/'.join(b),
                                     base_us=x['mean_us'], target_us=y['mean_us'],
                                     delta_us=y['mean_us']-x['mean_us'],
                                     delta_pct=100*(y['mean_us']/x['mean_us']-1)))
    if comparisons:
        write_csv(root / 'comparison.csv', comparisons)

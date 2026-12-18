"""Offline tests of the quiet-only overlay, study design and paired reductions."""
import csv
import json
from pathlib import Path
import tempfile
import unittest

import build
import quiet_study
import run
import worker


def probe(guard):
    return dict(before=[10]*5, after=[10]*5,
                ticks=[[999 if guard else 0, 999, 999, 999, 32, int(guard)]] +
                      [[10 if guard else 0, 20, 30, 40, 32, int(guard)]]*2)


class Quiet(unittest.TestCase):
    def test_staging(self):
        with tempfile.TemporaryDirectory() as tmp:
            ep = Path(tmp)/'ep'
            build.stage(ep, False, True)
            text = (ep/'src/internode.cu').read_text(encoding='utf8')
            self.assertIn('qs_collect(d2h_channel_addrs', text)
            self.assertIn('qs_guard && is_cached_dispatch && !low_latency_mode', text)
            self.assertIn('atomic_buffer_ptr, compact, qs_record);', text)
            self.assertIn('m.def("retest_quiet_mode"', (ep/'src/uccl_ep.cc').read_text())
            self.assertEqual(text.count('uccl::nvshmem_sync_with_same_gpu_idx('),
                (build.ROOT/'ep/src/internode.cu').read_text(encoding='utf8').count(
                    'uccl::nvshmem_sync_with_same_gpu_idx('))
            self.assertIn('test_loop', worker.normal_source(True).co_names)

    def test_plan(self):
        a = run.parse(['plan','--quiet-study','--repeats','4'])
        self.assertTrue(a.normal_only_build)
        cases = run.plan(a)
        self.assertEqual(len(cases), 12)
        self.assertEqual([c['backend']+'/'+c['quiet'] for c in cases[:6]],
            ['verbs/stock','urma/stock','urma/guard4','urma/guard4','urma/stock','verbs/stock'])
        self.assertTrue(all(c['suite']=='normal' and c['fence']=='on' for c in cases))
        smoke = run.plan(run.parse(['smoke','--job','sm','--quiet-study','--backend','urma']))
        self.assertEqual([c['tokens'] for c in smoke], [128,128])

    def test_bad_probe(self):
        with self.assertRaises(ValueError):
            quiet_study.stages(probe(True),3,False)
        with self.assertRaises(ValueError):
            quiet_study.stages(probe(False),4,False)
        r = probe(True)
        r['ticks'][2][1] = -1
        with self.assertRaises(ValueError):
            quiet_study.stages(r,3,True)

    def test_results(self):
        cases = run.plan(run.parse(['plan','--quiet-study','--repeats','2','--samples','3']))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for i,c in enumerate(cases):
                d = root/f'case{i:03d}'
                d.mkdir()
                guard = c['quiet']=='guard4'
                v = 10 if c['backend']=='verbs' else 11 if guard else 12
                records = []
                for op in ('dispatch_fp8_chunk32','dispatch_bf16_chunk32'):
                    rec = dict(op=op, direction='duplex', lanes=0, bytes=0,
                               us=[[100,v,v-1],[100,v-1,v]], payload=[0,0])
                    records.extend([rec,dict(rec, op=op+'_probe', probe=[probe(guard)]*2,
                                             us=[[100,15,15],[100,14,14]])])
                (d/'passed.json').write_text(json.dumps(dict(case=c, routes=['same'],records=records)))
            quiet_study.report(root)
            with (root/'quiet_summary.csv').open() as f:
                rows = list(csv.DictReader(f))
            self.assertEqual(len(rows),6)
            self.assertEqual([float(r['delta_us']) for r in rows[:3]], [2,-1,1])
            self.assertEqual(rows[1]['faster_rounds'],'2')
            with (root/'quiet_stages.csv').open() as f:
                guard = next(r for r in csv.DictReader(f) if r['mode']=='urma/guard4')
            self.assertEqual(float(guard['through_barrier2_us']),10)
            self.assertEqual(float(guard['quiet_total_us']),3)
            self.assertEqual(guard['inspect_timing'],'True')


if __name__ == '__main__':
    unittest.main()

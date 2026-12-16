"""CPU-only regression checks. No server configuration or torch required."""
import contextlib
import csv
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import build
import metrics
import run
import worker


class Retest(unittest.TestCase):
    def test_overlay(self):
        before = build.source_id()
        with tempfile.TemporaryDirectory() as tmp:
            for enabled in [True, False]:
                ep = Path(tmp) / str(enabled) / 'ep'
                build.stage(ep, enabled)
                src = (ep/'src/uccl_ep.cc').read_text(encoding='utf8')
                self.assertEqual('Buffer::retest_op' in src, enabled)
                self.assertEqual((ep/'src/operators.cu').exists(), enabled)
                self.assertIn('retest_native_fadd', (ep/'src/rdma.cpp').read_text(encoding='utf8'))
                self.assertIn('/ep_retest_', (ep/'src/proxy.cpp').read_text(encoding='utf8'))
        self.assertEqual(before, build.source_id())
        self.assertIn('test_loop', worker.normal_source().co_names)

    def test_smoke(self):
        args = run.parse(['smoke','--job','demo'])
        cases = run.plan(args)
        self.assertEqual([c['tokens'] for c in cases], [128,0,128,0])
        self.assertEqual(len(list(metrics.op_plan(cases[1]))), 10)
        self.assertEqual(len(set(metrics.op_plan(cases[1]))), 10)

    def test_matrix(self):
        cases = run.plan(run.parse(['plan','--directions','duplex,0to1,1to0','--fence','compare']))
        self.assertEqual(len(cases), 18)
        self.assertEqual(len(set(metrics.op_plan(cases[1]))), 50)
        self.assertEqual([c['fence'] for c in cases[:12:2]],
                         ['on','on','tail-off','tail-off','on','on'])
        self.assertTrue(all(c['fence']=='on' for c in cases if c['backend']=='verbs'))

    @patch('run.socket.if_nametoindex',return_value=5)
    @patch('run.Path.exists',return_value=True)
    def test_mask_and_fence(self, *_):
        with patch.dict(os.environ, dict(RETEST_GPU='4', RETEST_GPU_PCI='0000:12:00.0',
                          RETEST_MASTER='192.0.2.1', RETEST_IFACE='ctrl0',
                          RETEST_URMA_DEVICE='udmac9', URMA_LIBRARY_DIR='/lib',
                          URMA_INCLUDE_DIR='/include', UCCL_IB_HCA='stale')):
            for rank in (0,1):
                env = run.environment('urma',rank,'tail-off')
                self.assertEqual(env['LOCAL_RANK'],'0')
                self.assertEqual(env['CUDA_VISIBLE_DEVICES'],'4')
                self.assertEqual(env['UCCL_URMA_NORMAL_FADD_FENCE'],'tail-off' if rank else 'on')
                self.assertNotIn('UCCL_IB_HCA',env)

    def test_bad_args(self):
        for args in [['run'],['plan','--tokens','0'],['plan','--sizes','5'],
                     ['plan','--directions','0to1,0to1'],['run','--job','../x']]:
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                run.parse(args)

    def test_reduce(self):
        x = dict(op='write', lanes=1, direction='duplex', bytes=4096,
                 us=[[500,2,6],[800,4,2]], payload=[4096,4096])
        row = metrics.stats_row(x,3)
        self.assertEqual(row['mean_us'],5)
        self.assertEqual(row['rank0_GBps'],1.024)
        x['direction']='1to0'
        with self.assertRaises(ValueError):
            metrics.stats_row(x,3)
        x['us'][0]=[]
        self.assertEqual(metrics.stats_row(x,3)['mean_us'],3)
        for bad in [[1,2], [1,0,2], [1,float('nan'),2]]:
            x['us'][1]=bad
            with self.assertRaises(ValueError):
                metrics.stats_row(x,3)

    def test_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for idx, backend in enumerate(['verbs','urma']):
                d = root / f'case{idx}'
                d.mkdir()
                rec = dict(op='layout', lanes=0, bytes=0, direction='duplex',
                           payload=[0,0], us=[[8,5+idx,5+idx],[7,4,4]])
                case = dict(repeat=1, tokens=4096, backend=backend, fence='on', samples=3)
                out = dict(case=case, routes=['same'], records=[rec])
                (d/'passed.json').write_text(json.dumps(out))
            metrics.report(root)
            with (root/'comparison.csv').open() as f:
                self.assertAlmostEqual(float(next(csv.DictReader(f))['delta_pct']),20)
            out['routes']=['different']
            (d/'passed.json').write_text(json.dumps(out))
            with self.assertRaises(ValueError):
                metrics.report(root)

    def test_failure_saved_and_not_reused(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(run, 'HERE', Path(tmp)), \
                patch.dict(os.environ, RETEST_RANK='0'), patch.object(run,'environment',return_value={}), \
                patch.object(run,'build',return_value={}), patch.object(run,'source_id',return_value='s'), \
                patch.object(run.subprocess,'run',side_effect=RuntimeError('failed')):
            args = run.parse(['run','--job','demo'])
            with self.assertRaises(RuntimeError):
                run.main(args)
            status = Path(tmp)/'results/demo/node0/status.json'
            self.assertEqual(json.loads(status.read_text())['state'],'failed')
            with self.assertRaises(FileExistsError):
                run.main(args)


if __name__ == '__main__':
    unittest.main()

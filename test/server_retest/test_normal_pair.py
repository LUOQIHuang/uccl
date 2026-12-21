"""Offline checks. No CUDA/torch needed."""
import csv
import io
import contextlib
import json
import tempfile
import unittest
from pathlib import Path

import normal_pair as pair
import worker
import run


def sample(d, x, b):
    return dict(dispatch_us=d, decode_us=x, combine_us=b, total_us=d+x+b)


def record(precision='fp8', chunk=12, guard=False):
    x = 3 if precision == 'fp8' else 0
    def node(a,b):
        return dict(samples=[sample(999,x,999), a, b], checked=3,
                    burst_checked=12, guard=guard)
    return dict(precision=precision, chunk=chunk, nodes=[
        node(sample(10,x,90), sample(12,x,88)),
        node(sample(15,x,80), sample(8,x,94))])


class Paired(unittest.TestCase):
    def test_plan(self):
        cases = run.plan(run.parse(['plan','--normal-pair','--repeats','4']))
        self.assertEqual(len(cases),12)
        self.assertTrue(all(c['normal_pair'] and c['fence']=='on' for c in cases))
        self.assertEqual([c['quiet'] for c in cases[:6]],
                         ['stock','stock','guard4','guard4','stock','stock'])
        code = worker.normal_source(True,True)
        main = next(k for k in code.co_consts if getattr(k,'co_name',None)=='test_main')
        self.assertIn('record_route',main.co_names)
        self.assertIn('run_pair',main.co_names)
        self.assertNotIn('bench_kineto',main.co_names)
        self.assertIn('combine',main.co_names)  # original correctness loop remains
        for opts in (['--quiet-study'], ['--suite','ops'], ['--fence','tail-off']):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                run.parse(['plan','--normal-pair']+opts)

    def test_slower_end(self):
        c = run.plan(run.parse(['smoke','--job','p','--normal-pair']))[0]
        r = pair.reduce_row(record(), c)
        self.assertEqual(r['total_us'],104)
        self.assertEqual(r['dc_us'],101)
        self.assertEqual(r['dispatch_us'],9)
        self.assertEqual(r['combine_us'],92)
        self.assertEqual(r['used'],2)
        row = record()
        row['nodes'][0]['samples'][1]['total_us'] += 20
        with self.assertRaises(ValueError):
            pair.reduce_row(row,c)
        with self.assertRaises(ValueError):
            pair.reduce_row(record(guard=True),c)
        row = record()
        row['nodes'][1]['burst_checked'] = 0
        with self.assertRaises(ValueError):
            pair.reduce_row(row,c)

    def test_execution_and_corruption(self):
        # CPU stand-in for a two-copy route. Exercise the measurement/validation
        # control flow, not GPU synchronization or numerical FP8 behavior.
        from types import SimpleNamespace
        import numpy as np

        class Tensor(np.ndarray):
            def sum(self, dim): return super().sum(axis=dim)
            def float(self): return self
            def unsqueeze(self, dim): return np.expand_dims(self,dim)
            def to(self, dtype): return self.astype(dtype)
            def clone(self): return self.copy()
            def contiguous(self): return self.copy()
            def data_ptr(self): return self

        class Event:
            tick = 0
            def __init__(self, **kwargs): pass
            def record(self):
                Event.tick += 1
                self.tick = Event.tick
            def synchronize(self): pass
            def elapsed_time(self, other): return other.tick-self.tick

        class Backend:
            probe = None
            used = 0
            fault = ''
            Config = staticmethod(lambda *args: args)
            def retest_quiet_mode(self, guard, ptr, count):
                previous = self.used
                self.used = 0
                self.probe = ptr if count else None
                self.guard = guard
                return previous
            def dispatch(self,x,**kwargs):
                if self.probe is not None:
                    self.probe[0,4:] = [32,int(self.guard)]
                    self.used += 1
                if self.guard and self.fault=='payload':
                    x = -x
                return x,None,None,None,'route',None
            def combine(self,x,handle,config):
                return (x*2 + int(self.guard and self.fault=='combine'),None,None)

        cuda = SimpleNamespace(Event=Event,synchronize=lambda:None)
        torch = SimpleNamespace(cuda=cuda,uint8=np.uint8,int64=np.int64,bfloat16=np.float32,
            equal=np.array_equal,full=lambda shape,v,device,dtype:np.full(shape,v,dtype).view(Tensor))
        utils = SimpleNamespace(per_token_cast_to_fp8=lambda x:(x,np.ones_like(x)),
                                per_token_cast_back=lambda x,scale:x*scale)
        c = run.plan(run.parse(['smoke','--job','p','--normal-pair']))[2]
        ep = Backend()
        records = []
        x = np.arange(6,dtype=np.float32).reshape(2,3).view(Tensor)
        mask = np.ones((2,2),dtype=np.float32).view(Tensor)
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            def execute():
                pair.run(c,torch,SimpleNamespace(barrier=lambda:None),ep,utils,lambda x:[x,x],
                         Path(tmp),records,ep,x,mask,None,None,None,24,512,512)
            execute()
            self.assertEqual(len(records),4)
            for ep.fault, message in [('payload','Dispatch payload'),('combine','Combine differs')]:
                with self.assertRaisesRegex(RuntimeError,message):
                    execute()

    def test_report(self):
        cases = run.plan(run.parse(['smoke','--job','p','--normal-pair']))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for i,c in enumerate(cases):
                p = root/f'case{i:03d}'
                p.mkdir()
                data = dict(case=c,routes=['r0','r1'],
                            records=[record(a,b,c['quiet']=='guard4') for a,b in pair.CASES])
                (p/'passed.json').write_text(json.dumps(data))
            pair.report(root)
            with (root/'pair_summary.csv').open() as f:
                out = list(csv.DictReader(f))
            self.assertEqual(len(out),18)
            self.assertTrue(all(float(r['delta_us'])==0 for r in out))
            data['routes'][0]='changed'
            (p/'passed.json').write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                pair.report(root)


if __name__=='__main__':
    unittest.main()

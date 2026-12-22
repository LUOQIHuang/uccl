"""Two-rank BF16 Dispatch diagnostics. No input payload is written to disk."""
import functools
import inspect
import json
import os
import threading
import time
from pathlib import Path

FIELDS = ("num_sms", "num_max_nvl_chunked_send_tokens", "num_max_nvl_chunked_recv_tokens",
          "num_max_rdma_chunked_send_tokens", "num_max_rdma_chunked_recv_tokens")


def emit(kind, **values):
    line = dict(event=kind, pid=os.getpid(), rank=os.environ.get("HT_RANK"),
                ns=time.monotonic_ns(), **values)
    raw = json.dumps(line, separators=(",", ":"))
    print("HT_DIAG", raw, flush=True)
    with (Path("/work/run/evidence") / ("events-%d.jsonl" % os.getpid())).open("a") as f:
        f.write(raw + "\n")


def config(cfg):
    return [int(getattr(cfg, k)) for k in FIELDS]


def check_config(dispatch, combine, variant):
    if combine != [20, 10, 256, 16, 128]:
        raise ValueError("unexpected Combine config " + str(combine))
    if variant != "stock":
        target = [20, 24, 256] + ([12, 132] if variant == "c12" else [16, 128])
        if dispatch != target:
            raise ValueError("Dispatch override not applied: " + str(dispatch))


def offsets(cfg, hidden, topk, rank, channel=9, slot=10):
    """SymBuffer<uint8_t> for 2 ranks, one GPU per node, no scales."""
    sms, _, _, chunk, capacity = cfg
    if sms % 2 or not 0 <= channel < sms // 2 or not 0 <= slot < capacity:
        raise ValueError("outside channel or slot range")
    stride = (2 * hidden + 8 + 8 * topk + 15) // 16 * 16
    tag = 2 * hidden + 4
    start = slot // chunk * chunk

    def base(ch, peer):
        return (ch * 2 + peer) * capacity * stride

    send = base(channel, 1 - rank)
    receive = base(channel + sms // 2, 1 - rank)
    return dict(stride=stride, send_tag=send + slot * stride + tag,
                recv_tag=receive + slot * stride + tag,
                send_start=send + start * stride,
                remote_start=base(channel + sms // 2, rank) + start * stride,
                start_slot=start, max_bytes=chunk * stride)


def start_reader(buf, info, seq):
    # Only arm on an explicitly synchronized diagnostic pass. No GPU stores.
    # If the call hangs, try a small D2H copy on another stream. A busy GPU
    # can also block this copy. A missing sample is never a negative result.
    import torch
    scratch = getattr(buf, "scratch", None)
    if (not isinstance(scratch, torch.Tensor) or not scratch.is_cuda or
            not scratch.is_contiguous() or scratch.dtype != torch.uint8):
        emit("reader_unavailable", seq=seq)
        return None
    device = scratch.device
    flat = scratch.view(-1)
    tags = [info[key] + delta * info["stride"] for key in ("send_tag", "recv_tag")
            for delta in (-1, 0, 1)]
    if min(tags) < 0 or max(tags) + 4 > flat.numel():
        emit("reader_out_of_range", seq=seq)
        return None
    stop = threading.Event()

    def sample():
        if stop.wait(3):
            return
        emit("reader_begin", seq=seq)
        try:
            with torch.cuda.device(device), torch.no_grad():
                stream = torch.cuda.Stream(device=device)
                host = torch.empty((6, 4), dtype=torch.uint8, pin_memory=True)
                for number in range(3):
                    if stop.is_set():
                        break
                    with torch.cuda.stream(stream):
                        for dst, pos in zip(host, tags):
                            dst.copy_(flat[pos:pos + 4], non_blocking=True)
                    stream.synchronize()
                    if stop.is_set():
                        break
                    values = [hex(int.from_bytes(bytes(v), "little")) for v in host.tolist()]
                    emit("slot_sample", seq=seq, sample=number, send=values[:3], recv=values[3:])
                    if stop.wait(1):
                        break
        except Exception as exc:
            emit("reader_error", seq=seq, error=str(exc)[:250])

    threading.Thread(target=sample, daemon=True).start()
    return stop


def install(cls):
    if getattr(cls, "_ht_diag_installed", False):
        return
    mode = os.environ["HT_MODE"]
    variant = os.environ["HT_VARIANT"]
    emit("hook", mode=mode, variant=variant, source=inspect.getfile(cls))
    counters = {"dispatch": 0, "combine": 0}

    def wrap(name, original):
        signature = inspect.signature(original)

        @functools.wraps(original)
        def call(self, *args, **kwargs):
            import torch
            counters[name] += 1
            seq = counters[name]
            if seq > 256:
                return original(self, *args, **kwargs)
            bound = signature.bind(self, *args, **kwargs)
            bound.apply_defaults()
            params = bound.arguments
            x = params["x"]
            data = x[0] if isinstance(x, tuple) else x
            rank = int(self.rank)
            if rank != int(os.environ["HT_RANK"]) or self.group_size != 2:
                raise ValueError("expected the ht_02 two-rank group")
            d = config(self.get_dispatch_config(2))
            c = config(self.get_combine_config(2))
            cfg = params.get("config")
            if cfg is not None:
                if name == "dispatch":
                    d = config(cfg)
                else:
                    c = config(cfg)
            emit("enter", op=name, seq=seq, shape=list(data.shape), dtype=str(data.dtype),
                 async_finish=params.get("async_finish"), dispatch=d, combine=c,
                 handle=params.get("handle") is not None)
            check_config(d, c, variant)
            idx = params.get("topk_idx")
            stop = None
            sync = mode == "sync" or (mode == "probe" and seq <= 8)
            if (name == "dispatch" and idx is not None and not isinstance(x, tuple)
                    and data.dtype == torch.bfloat16 and d[0] == 20):
                n, hidden = data.shape
                info = offsets(d, hidden, idx.shape[1], rank)
                emit("target", seq=seq, topk=idx.shape[1], **info)
                if sync:
                    if mode == "sync" and params.get("previous_event") is not None:
                        params["previous_event"].current_stream_wait()
                    mask = params.get("is_token_in_rank")
                    if mask is not None:
                        first = 9 * ((n + 9) // 10)
                        remote = int(mask[first:, 1-rank].sum().item())
                        emit("route", seq=seq, ch9_remote=remote, covers=remote > 10)
                    stop = start_reader(self, info, seq)
            try:
                result = original(self, *args, **kwargs)
                emit("returned", op=name, seq=seq)
                if sync:
                    torch.cuda.synchronize()
                    emit("gpu_done", op=name, seq=seq)
                return result
            except Exception as exc:
                emit("error", op=name, seq=seq, detail=str(exc)[:300])
                raise
            finally:
                if stop:
                    stop.set()
        return call

    for name in counters:
        setattr(cls, name, wrap(name, getattr(cls, name)))
    cls._ht_diag_installed = True

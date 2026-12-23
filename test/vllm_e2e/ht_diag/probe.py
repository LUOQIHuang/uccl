"""Fresh-handle Dispatch+Combine with an independent token/routing oracle."""
import ctypes
import datetime
import hashlib
import os
from pathlib import Path
import traceback
from audit import emit, install


def route(rank, count, size=256):
    # 256 tokens / 10 channels -> ch9 owns input rows 234..255.
    # Always send to self. Only the first count ch9 rows also go to the peer.
    for i in range(size):
        local = [rank * 30 + (i + j) % 30 for j in range(4)]
        if i < 234 + count:
            local[2:] = [(1 - rank) * 30 + (i + j) % 30 for j in (2, 3)]
        yield local


def pci():
    errors = []
    for lib, sym in (("libmcruntime.so", "mcDeviceGetPCIBusId"),
                     ("libruntime_cu.so", "cudaDeviceGetPCIBusId")):
        try:
            query = getattr(ctypes.CDLL(lib), sym)
            buf = ctypes.create_string_buffer(64)
            if query(buf, len(buf), 0) == 0:
                return buf.value.decode().lower()
        except (AttributeError, OSError) as exc:
            errors.append(str(exc))
    emit("pci_unavailable", details=errors)
    return None


def main():
    import torch
    import torch.distributed as dist
    rank = int(os.environ["HT_RANK"])
    os.environ.update(LOCAL_RANK="0", LOCAL_WORLD_SIZE="1", RANK=str(rank), WORLD_SIZE="2")
    if torch.cuda.device_count() != 1:
        raise RuntimeError("expected one visible GPU")
    torch.cuda.set_device(0)
    bdf = pci()
    emit("device", bdf=bdf, visible=os.environ.get("CUDA_VISIBLE_DEVICES"),
         torch=str(torch.__version__), gpu=torch.cuda.get_device_name(0))
    if bdf and bdf.split(":")[-2:] != ["26", "00.0"]:
        raise RuntimeError("unexpected GPU bus address")
    from deep_ep import Buffer
    install(Buffer)
    dist.init_process_group("nccl", rank=rank, world_size=2,
                            init_method="tcp://141.61.10.45:" + os.environ["HT_PORT"],
                            timeout=datetime.timedelta(seconds=180))
    group = dist.group.WORLD
    d = Buffer.get_dispatch_config(2)
    c = Buffer.get_combine_config(2)
    for op, cfg in (("dispatch", d), ("combine", c)):
        if cfg.get_rdma_buffer_size_hint(4096, 2) > 2**30:
            raise ValueError(op + " exceeds 1 GiB")
    buffer = Buffer(group, num_nvl_bytes=2**30, num_rdma_bytes=2**30,
                    low_latency_mode=False, explicitly_destroy=True)
    libs = sorted({line.split()[-1] for line in Path("/proc/self/maps").read_text().splitlines()
                   if any(key in line for key in ("/uccl/ep.", "/libmcruntime.so", "/libibverbs.so"))})
    emit("runtime", libs={path: hashlib.sha256(Path(path).read_bytes()).hexdigest()
                          for path in libs if Path(path).is_file()})
    if buffer.runtime.get_num_rdma_ranks() != 2:
        raise RuntimeError("not an internode group")
    def prepare(seq, count):
        # CPU oracle independent of the EP layout and the order of received rows.
        size = (256, 128, 64, 1)[seq-9] if seq > 8 and os.getenv("HT05_PROFILE") else 256

        def payload(src):
            x = ((torch.arange(size * 2048).view(size, 2048) + 19*seq + src*7) % 251)
            x[:, 0] = src
            x[:, 1] = torch.arange(size)
            return x.to(torch.bfloat16)

        x = payload(rank)
        ids = torch.tensor(list(route(rank, count, size)), dtype=torch.int64, device="cuda")
        weights = torch.full((size, 4), 0.25, dtype=torch.float32, device="cuda")
        return seq, count, x, x.cuda(), ids, weights, payload

    def issue(case):
        seq, count, x, gpu_x, ids, weights, payload = case
        emit("case", seq=seq, count=count, rows=len(x), burst=seq > 8)
        per, rdma, expert, mask, event = buffer.get_dispatch_layout(ids, 60, async_finish=True)
        event.current_stream_wait()
        if rdma is None:
            raise RuntimeError("missing RDMA layout")
        recv, idx, wt, _, handle, event = buffer.dispatch(
            x=gpu_x, topk_idx=ids, topk_weights=weights,
            num_tokens_per_rank=per, num_tokens_per_rdma_rank=rdma,
            num_tokens_per_expert=expert, is_token_in_rank=mask, async_finish=True)
        event.current_stream_wait()
        if seq <= 4 and count > 10:
            from audit import offsets, config
            scratch = getattr(buffer, "scratch", None)
            if (isinstance(scratch, torch.Tensor) and scratch.is_cuda and
                    scratch.dtype == torch.uint8 and scratch.is_contiguous() and d.num_sms == 20):
                info = offsets(config(d), 2048, 4, rank)
                raw = {}
                for key in ("send_tag", "recv_tag"):
                    pos = info[key]
                    value = scratch.view(-1)[pos:pos+4].cpu().tolist()
                    raw[key] = hex(int.from_bytes(bytes(value), "little"))
                emit("calibration", seq=seq, **raw)
        result, _, event = buffer.combine(x=recv, handle=handle, async_finish=True)
        event.current_stream_wait()
        return case, recv, idx, wt, result, handle

    def verify(case, recv, idx, wt, result, handle):
        seq, count, x, gpu_x, ids, weights, payload = case
        expected = []
        indices = []
        for src in range(2):
            size = len(x) if src == rank else min(len(x), 234 + count)
            expected.append(payload(src)[:size])
            global_idx = torch.tensor(list(route(src, count, len(x))))[:size]
            indices.append(torch.where(global_idx // 30 == rank, global_idx % 30, -1))
        expected = torch.cat(expected)
        indices = torch.cat(indices)
        recv = recv.cpu()
        keys = recv[:, 0].int()*256 + recv[:, 1].int()
        order = keys.argsort()
        combined = x.float()
        combined[:234 + count] *= 2
        checks = dict(payload=torch.equal(recv[order], expected),
                      experts=torch.equal(idx.cpu()[order], indices),
                      weights=torch.equal(wt.cpu()[order], (indices >= 0).float()*0.25),
                      combine=torch.equal(result.cpu(), combined.to(torch.bfloat16)))
        emit("checked", seq=seq, count=count, **checks)
        ok = torch.tensor([int(all(checks.values()))], device="cuda")
        dist.all_reduce(ok)
        if ok.item() != 2:
            raise RuntimeError("payload or routing mismatch on at least one rank")

    counts = [10, 11, 12, 22]
    for seq, count in enumerate(counts * 2, 1):
        verify(*issue(prepare(seq, count)))
    # Keep input and handle lifetimes across all four calls. Enqueue stream waits
    # but defer CPU copies, checks and collectives until the entire burst is issued.
    burst = [prepare(seq, count) for seq, count in enumerate(counts, 9)]
    torch.cuda.synchronize()
    pending = [issue(case) for case in burst]
    for item in pending:
        verify(*item)
    # Release outstanding tensors while their recorded EP streams still exist.
    import gc
    torch.cuda.synchronize()
    del item, pending, burst
    gc.collect()
    torch.cuda.synchronize()
    dist.barrier()
    buffer.destroy()
    del buffer
    gc.collect()
    dist.destroy_process_group()
    emit("probe_pass", rounds=12)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        traceback.print_exc()
        emit("probe_failed")
        os._exit(1)

  // Inserted inside Buffer in the disposable benchmark source tree only.
  void retest_op(int op, int lanes, int bytes, uintptr_t stream) {
    if (!available || !d_handles || !atomic_buffer_ptr || !rdma_buffer_ptr ||
        low_latency_mode || num_ranks != 2 || num_rdma_ranks != 2 ||
        num_d2h_channel_addrs != kNumProxyThs * kChannelPerProxy ||
        op < 0 || op > 5 || lanes < 1 || lanes > num_d2h_channel_addrs ||
        (op <= 1 && lanes != 1) || bytes < 0 || bytes >= (1 << 24) ||
        bytes % 4 || ((op == 3 || op == 5) && !bytes) ||
        2LL * lanes * bytes > num_rdma_bytes ||
        lanes * sizeof(uint64_t) > kAtomicBufferSize)
      throw std::invalid_argument("invalid Normal operator probe");
    retest_launch(d_handles, num_d2h_channel_addrs, 1 - rank, op, lanes,
                  bytes, reinterpret_cast<uint64_t>(atomic_buffer_ptr), stream);
  }

  std::vector<uint64_t> retest_counters() {
    if (!available || !atomic_buffer_ptr || low_latency_mode)
      throw std::runtime_error("Normal atomic buffer unavailable");
    std::vector<uint64_t> counters(kNumProxyThs * kChannelPerProxy);
    CUDA_CHECK(cudaMemcpy(counters.data(), atomic_buffer_ptr,
                          counters.size() * sizeof(uint64_t),
                          cudaMemcpyDeviceToHost));
    return counters;
  }

# Copy to local.sh on each machine. Do not commit local.sh.
export RETEST_RANK=0                   # 0 on master, 1 on peer
export RETEST_MASTER=                  # master IPv4, same on both nodes
export RETEST_IFACE=                   # local TCP interface name
export RETEST_GPU=0                    # physical ordinal, before masking
export RETEST_GPU_PCI=                 # e.g. 0000:45:00.0, from mx-smi
export RETEST_PYTHON=python3           # MetaX torch + nanobind
export MACA_PATH=/opt/maca
export CUCC_TARGETS=xcore1000
export MAX_JOBS=4

# Only needed for the selected backend(s).
export RETEST_HCA=                     # exact verbs device name, port 1
export RETEST_GID=                     # GID index
export RETEST_URMA_DEVICE=             # exact non-bond device
export URMA_INCLUDE_DIR=               # directory containing urma_api.h
export URMA_LIBRARY_DIR=               # directory containing liburma.so
# export RETEST_EXTRA_LIBS=/your/native/lib:/your/provider/lib
# export RETEST_PORT=36500

#!/usr/bin/env bash
# Isolated, paired HT05 profiles. Keep the original ht04 runtime untouched.
set -euo pipefail
umask 077
here=$(cd -- "$(dirname -- "$0")" && pwd -P)
export HT05_ROOT="${HT05_ROOT:-$HOME/uccl-ht05-build}"
case "${1:-}" in
  build)
    export MACA_PATH="${MACA_PATH:-/opt/maca-3.7.0}" CUCC_TARGETS="${CUCC_TARGETS:-xcore1000}"
    export CUDA_HOME="$MACA_PATH/tools/cu-bridge" CUDA_PATH="$MACA_PATH/tools/cu-bridge"
    export PATH="$CUDA_HOME/bin:$CUDA_HOME/tools:$MACA_PATH/mxgpu_llvm/bin:$MACA_PATH/bin:$PATH"
    export LD_LIBRARY_PATH="$MACA_PATH/lib:$MACA_PATH/mxgpu_llvm/lib:${URMA_LIBRARY_DIR:?set URMA_LIBRARY_DIR}${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
    export MAX_JOBS="${MAX_JOBS:-4}"
    test -f "${URMA_INCLUDE_DIR:?set URMA_INCLUDE_DIR}/urma_api.h" && test -f "$URMA_LIBRARY_DIR/liburma.so" ||
      { echo 'Need the UMDK SDK headers and liburma.so' >&2; exit 1; }
    "${HT05_PYTHON:-python3.10}" -c 'import sys,torch,nanobind; print(sys.version,torch.__version__,nanobind.__version__); assert sys.version_info[:2]==(3,10)'
    exec "${HT05_PYTHON:-python3.10}" -B "$here/wr_build.py" --ht05 "$HT05_ROOT" ;;
  status|stop)
    # Collection must work even when the build directory has been moved.
    HT_BACKEND=urma exec bash "$here/run.sh" "$1" "${2:?job}" c12 ;;
  env|check|probe|serve|request) ;;
  *) echo 'ht05.sh build | env | {check|probe|serve|status|request|stop} job [full|guard|control]' >&2; exit 2 ;;
esac
export HT_BACKEND=urma HT05_PROFILE="${3:-full}"
case "$HT05_PROFILE" in full|guard|control) ;; *) echo 'invalid profile' >&2; exit 2 ;; esac
UCCL_BUILD_ROOT=$(cd -- "$HT05_ROOT" && pwd -P)
UCCL_EXPECTED_SO_SHA=$(python3 -B "$here/ht05_verify.py" "$UCCL_BUILD_ROOT")
export UCCL_BUILD_ROOT UCCL_EXPECTED_SO_SHA
if [[ "$1" == env ]]; then
  printf 'export UCCL_BUILD_ROOT=%q\nexport UCCL_EXPECTED_SO_SHA=%q\n' "$UCCL_BUILD_ROOT" "$UCCL_EXPECTED_SO_SHA"
  exit
fi
exec bash "$here/run.sh" "$1" "${2:?job}" c12

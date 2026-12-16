#!/usr/bin/env bash
set -euo pipefail
here=$(cd -- "$(dirname -- "$0")" && pwd)
if [[ -n "${RETEST_CONFIG:-}" ]]; then
  source "$RETEST_CONFIG"
elif [[ -f "$here/local.sh" ]]; then
  source "$here/local.sh"
fi
export MACA_PATH=${MACA_PATH:-/opt/maca}
export CUCC_TARGETS=${CUCC_TARGETS:-xcore1000}
export MACA_CLANG_PATH="$MACA_PATH/mxgpu_llvm/bin"
export CUCC_PATH="$MACA_PATH/tools/cu-bridge"
export CUDA_HOME="$CUCC_PATH" CUDA_PATH="$CUCC_PATH"
export PATH="$CUCC_PATH/bin:$CUCC_PATH/tools:$MACA_CLANG_PATH:$MACA_PATH/bin:$PATH"
export LD_LIBRARY_PATH="${RETEST_EXTRA_LIBS:+$RETEST_EXTRA_LIBS:}$MACA_PATH/lib:$MACA_PATH/mxgpu_llvm/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
export PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
exec "${RETEST_PYTHON:-python3}" "$here/run.py" "$@"

"""Create a launch script for the ht_02 harness without editing the installed copy."""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent
TEMPLATE = ROOT.parent / "results/ht_02/harness/launch.sh"
MODES = ("probe", "trace", "sync", "serve")


def change(text, before, after):
    if text.count(before) != 1:
        raise ValueError("Unexpected launch template: " + before)
    return text.replace(before, after)


def render(mode, variant, port):
    if mode not in MODES or variant not in ("stock", "c12", "c16"):
        raise ValueError("mode or variant")
    if not 1024 <= int(port) <= 65535:
        raise ValueError("invalid probe port")
    text = TEMPLATE.read_text(encoding="utf8")
    text = change(text, 'source "$(dirname -- "$0")/common.sh"', 'source "$HT_PKG/common.sh"')
    lines = [
        'envs+=(-e HT_MODE=%s -e HT_VARIANT=%s -e "HT_RANK=$rank" -e HT_PORT=%d)' %
        (mode, variant, int(port)),
        'devices+=(--mount type=bind,src="$HT_TOOLS",dst=/opt/htdiag,readonly)',
        'printf "%%s\\n" "mode=%s" "variant=%s" "port=%d" >> "$rank_dir/evidence/config.txt"' %
        (mode, variant, int(port)),
    ]
    if variant != "stock":
        # Config rounds 128 to 132 at chunk=6. Keep the same actual stride at 12.
        cfg = "20,24,256,12,132" if variant == "c12" else "20,24,256,16,128"
        lines.append("envs+=(-e UCCL_EP_DISPATCH_CONFIG=" + cfg + ")")
    if mode in ("trace", "sync"):
        text = change(text, "-e PYTHONPATH=/opt/uccl-latest ",
                      "-e PYTHONPATH=/opt/htdiag/hook:/opt/uccl-latest ")
    anchor = '"$' + '{DOCKER[@]}" run -d'
    text = change(text, anchor, "\n".join(lines) + "\n" + anchor)
    command = 'exec /home/z00970444/vllm-arm-build/env-0.21.0/bin/vllm serve /models/qwen "$@"'
    if mode == "probe":
        text = change(text, command, 'exec "$py" /opt/htdiag/probe.py')
    return text


if __name__ == "__main__":
    print(render(*sys.argv[1:]), end="")

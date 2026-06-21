"""Patch the bundled mel spectrogram front-end to pin its global max, enabling
embedding caching (spike #7 latency follow-up, option A2 — revived).

The bundled ``melspectrogram.onnx`` ends with a global ``ReduceMax``
(node ``ReduceMax_24``, no ``axes``) used to subtract the window's loudest
frame from every frame. That global dependence breaks mel shift-invariance on
speech: when the wake word enters the 2 s window the global max changes, so
``mel_N[f] != mel_{N-1}[f+8]`` and the 15-of-16 embedding reuse that A2 relies
on becomes invalid (per-clip peak-score drift up to 0.058, recall 9/10 -> 8/10).

Pinning the max to a constant ``C`` (above the loudest real frame) removes the
content-dependent term and restores exact shift-invariance (verified: diff
0.0 on speech). The existing classifier tolerates the modest level shift:
real-voice recall is 10/10 @0.4 with 0 false positives, and cached-predict
parity is exact.

The pin value ``C`` was calibrated from the 10 real wake clips + noise
recordings: the observed ``Sub_23`` (pre-RaiseMax) max ranged from -5.0
(noise) to 15.78 (loudest wake clip). ``C = 16.0`` sits just above that with a
small safety margin. A louder real utterance could exceed it and silently
re-introduce drift, so C should be re-checked if recordings with higher
loudness are added; alternatively a retrain through the pinned front-end
would remove the constraint (deferred — the free win works as-is).

Run on the Pi 4 (target hardware):

    uv run python scripts/patch_mel_pinned.py
    # -> wakeword-training/melspectrogram.pinned.onnx

Verify (shift-invariance + benchmark) via scripts/profile_wakeword.py with
``--mel wakeword-training/melspectrogram.pinned.onnx`` and the cached-detector
tests in src/jaapje/test_wake_word_cached.py.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import onnx
from onnx import TensorProto, helper

# Calibrated 2026-06-21 from recordings/jaapje_*.wav + recordings/noise/*.wav.
# Observed Sub_23 max: -5.0 (noise) .. 15.78 (loudest wake clip).
DEFAULT_C = 16.0


def _find_global_reduce_max_for_sub(graph: onnx.GraphProto) -> tuple[int, onnx.NodeProto] | None:
    sub_inputs: set[str] = set()
    for n in graph.node:
        if n.op_type == "Sub":
            sub_inputs.update(n.input)
    for i, n in enumerate(graph.node):
        if n.op_type != "ReduceMax":
            continue
        axes = None
        for attr in n.attribute:
            if attr.name == "axes":
                axes = onnx.helper.get_attribute_value(attr)
                break
        if axes is not None and len(axes) > 0:
            continue
        if len(n.output) == 0:
            continue
        if n.output[0] in sub_inputs:
            return i, n
    return None


def patch_mel(input_path: Path, output_path: Path, c: float) -> None:
    """Replace the global ReduceMax node with a Constant scalar C."""
    m = onnx.load(str(input_path))
    graph = m.graph
    found_idx = -1
    found_node = None
    for i, n in enumerate(graph.node):
        if n.op_type == "ReduceMax" and n.name == "ReduceMax_24":
            found_idx, found_node = i, n
            break
    if found_node is None:
        fallback = _find_global_reduce_max_for_sub(graph)
        if fallback is not None:
            found_idx, found_node = fallback
    if found_node is None:
        all_reduce_max = [
            f"op_type={n.op_type} name={n.name!r}" for n in graph.node if n.op_type == "ReduceMax"
        ]
        listing = "\n  ".join(all_reduce_max) if all_reduce_max else "(none)"
        print(
            "ERROR: no global ReduceMax feeding a Sub node found in mel graph. "
            f"ReduceMax nodes found:\n  {listing}",
            file=sys.stderr,
        )
        sys.exit(1)
    out_name = found_node.output[0]
    const_node = helper.make_node(
        "Constant",
        [],
        [out_name],
        name="Constant_PinMax",
        value=helper.make_tensor("value", TensorProto.FLOAT, [], [c]),
    )
    graph.node.remove(graph.node[found_idx])
    graph.node.insert(found_idx, const_node)
    onnx.checker.check_model(m)
    onnx.save(m, str(output_path))
    print(f"Patched {input_path.name} -> {output_path}")
    print(f"  {found_node.name or 'ReduceMax'} replaced with Constant C = {c}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--input",
        default=None,
        help="Source melspectrogram.onnx (default: bundled mel from livekit.wakeword)",
    )
    p.add_argument(
        "--output",
        default="wakeword-training/melspectrogram.pinned.onnx",
        help="Output path (default: %(default)s)",
    )
    p.add_argument("--c", type=float, default=DEFAULT_C, help="Pin constant (default: %(default)s)")
    args = p.parse_args(argv)
    if args.input is None:
        from livekit.wakeword.resources import get_mel_model_path

        args.input = str(get_mel_model_path())
    inp = Path(args.input)
    out = Path(args.output)
    if not inp.exists():
        print(f"Input not found: {inp}", file=sys.stderr)
        return 2
    out.parent.mkdir(parents=True, exist_ok=True)
    patch_mel(inp, out, args.c)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

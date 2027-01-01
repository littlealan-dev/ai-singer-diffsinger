"""Apply the same continuity pass offline to an existing SoulX take."""

import argparse
import json
from pathlib import Path

import numpy as np
import soundfile as sf

from .continuity import repair_sustains


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="24 kHz mono SoulX WAV")
    parser.add_argument(
        "pitch", type=Path, help="Aligned target F0 in Hz, 50 fps, one-dimensional .npy"
    )
    parser.add_argument(
        "plan", type=Path, help="CHIMERA plan JSON with segments in seconds"
    )
    parser.add_argument("output", type=Path, help="New WAV file")
    parser.add_argument(
        "--offset-seconds",
        default=0.0,
        type=float,
        help="Start of this audio chunk on the plan timeline",
    )
    parser.add_argument(
        "--pcm16",
        action="store_true",
        help="Validate and write 16-bit PCM instead of float WAV",
    )
    parser.add_argument(
        "--reference",
        type=Path,
        help="Aligned dry CHIMERA WAV for this exact 24 kHz mono take or chunk",
    )
    args = parser.parse_args(argv)
    audio, rate = sf.read(args.input, dtype="float32")
    reference = None
    if args.reference is not None:
        reference, ref_rate = sf.read(args.reference, dtype="float32")
        if ref_rate != rate:
            parser.error("Reference and SoulX WAV sample rates must match")
    pitch = np.load(args.pitch, allow_pickle=False)
    plan = json.loads(args.plan.read_text(encoding="utf-8"))
    result = repair_sustains(
        audio,
        pitch,
        plan["segments"],
        sample_rate=rate,
        offset_seconds=args.offset_seconds,
        pcm16=args.pcm16,
        reference=reference,
    )
    with args.output.open("x+b") as dest:
        sf.write(
            dest,
            result,
            rate,
            format="WAV",
            subtype="PCM_16" if args.pcm16 else "FLOAT",
        )


if __name__ == "__main__":
    main()

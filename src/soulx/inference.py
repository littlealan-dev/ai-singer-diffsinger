"""Private, offline SoulX process. One request at a time per process."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import itertools
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly

from src.soulx.continuity import repair_sustains
from src.soulx.resonance import shape

RATE = 24000
HOP = 480


def verify(root):
    index = json.loads(Path(__file__).with_name("bundle.json").read_text())
    for name, expected in index["sha256"].items():
        digest = hashlib.sha256()
        with (root / name).open("rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                digest.update(block)
        if digest.hexdigest() != expected:
            raise ValueError(f"Wrong SoulX asset {name}")


# The speech encoder hears only the first 30 s of its input. Later words are lost.
LIMIT = 30 * RATE - HOP
RUN_UP = RATE // 2


def chunks(size, segments, cuts):
    """Split a take into (lead, start, end) samples on the 20 ms grid, each under 30 s.

    SoulX's own splitter needs regular silences and can otherwise send up to 45 s.
    Follow its approach within the limit. Cut 10-28 s ahead at the last rest, else at the
    last phrase, word or syllable (see cutPoints in worker.mjs). Convert from lead, the
    block before the piece, and discard everything ahead of start.
    """
    marks = [(int(t * 50 + 1e-6) * HOP, kind) for t, kind in cuts]
    edges = [0, *(round(s[k] * RATE) for s in segments for k in ("t0", "t1")), size]
    rests = [(a, b) for a, b in zip(edges[::2], edges[1::2]) if b - a >= 0.2 * RATE]

    def breaks(kind, lo, hi):
        if kind != "rest":
            return [at for at, k in marks if k == kind and lo <= at <= hi]
        # The middle of a rest, or the nearest point to it within the range.
        nearest = ((a, b, min(max((a + b) // 2, lo), hi) // HOP * HOP) for a, b in rests)
        return [at for a, b, at in nearest if a <= at <= b]

    bounds = [0]
    while size - bounds[-1] > (LIMIT - RUN_UP if bounds[-1] else LIMIT):
        lo = bounds[-1] + 10 * RATE
        hi = min(bounds[-1] + 28 * RATE, size - 2 * RATE)
        found = (breaks(k, lo, hi) for k in ("rest", "phrase", "word", "syllable"))
        bounds.append(max(next(filter(None, found), [hi // HOP * HOP])))

    for start, end in itertools.pairwise([*bounds, size]):
        lead = 0
        if start:
            latest, earliest = start - RUN_UP, max(0, end - LIMIT)
            silences = [(a + b) // 2 // HOP * HOP for a, b in rests]
            blocks = [0, *silences, *breaks("phrase", 0, latest)]
            lead = max(at for at in blocks if at <= latest)
            if lead < earliest:
                # The whole block does not fit. Use as many of its words as possible.
                lead = min(breaks("word", earliest, latest), default=latest)
        yield lead, start, end


def finish(samples, guide, reference, segments, dsp):
    if (
        samples.shape != reference.shape
        or not np.isfinite(samples).all()
        or not samples.any()
    ):
        raise ValueError("Invalid converted audio or duration")
    r = dsp["resonance"]
    params = (
        r["reference_strength"],
        r["envelope_shift_down_fraction"],
        r["low_weight_db"],
    )
    if any(params):
        samples = shape(samples, reference, segments, guide, params)
    peak = np.max(np.abs(samples))
    if peak >= 1:
        samples = samples * (0.98 / peak)
    return repair_sustains(
        samples, guide, segments, sample_rate=RATE, reference=reference, pcm16=True
    )


class Converter:
    def __init__(self, root, device):
        verify(root)
        self.root = root
        self.device = device
        self.prompts = {}
        sys.path.insert(0, str(root / "code"))
        import torch
        from soulxsinger.models.modules import whisper_encoder as whisper
        from soulxsinger.models.soulxsinger_svc import SoulXSingerSVC
        from soulxsinger.utils.file_utils import load_config

        torch.set_num_threads(4)
        torch.set_num_interop_threads(1)
        if device == "mps" and not torch.backends.mps.is_available():
            raise RuntimeError(
                "Metal unavailable. Use a GPU-enabled Mac session or select cpu explicitly."
            )
        assets = root / "models"
        spec = importlib.util.spec_from_file_location(
            "rmvpe", root / "code/preprocess/tools/f0_extraction.py"
        )
        fx = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fx)
        # Keep the upstream code unchanged. Redirect the two hardcoded Hugging Face IDs locally.
        with contextlib.ExitStack() as stack:
            for cls in (whisper.WhisperFeatureExtractor, whisper.WhisperModel):
                local = cls.from_pretrained(
                    str(assets / "whisper-base"), local_files_only=True
                )
                stack.enter_context(
                    patch.object(cls, "from_pretrained", return_value=local)
                )
            self.pitch = fx.F0Extractor(
                str(assets / "rmvpe/rmvpe.pt"),
                device="cpu",
                verbose=False,
                max_duration=3600,
            )
            model = SoulXSingerSVC(
                load_config(str(root / "code/soulxsinger/config/soulxsinger.yaml"))
            )
        state = torch.load(
            str(assets / "model-svc.pt"),
            map_location="cpu",
            weights_only=True,
            mmap=True,
        )
        model.load_state_dict(state["state_dict"], strict=True, assign=True)
        self.model = model.eval().to(device)
        if device == "mps":
            model.mel.to("cpu")
            model.vocoder.to("cpu")
            mel, vocoder = model.mel.forward, model.vocoder.forward
            model.mel.forward = lambda x: mel(x.cpu()).to(device)
            model.vocoder.forward = lambda x: vocoder(x.cpu())

    def load(self, path):
        import torch
        from soulxsinger.utils.audio_utils import load_wav

        audio = load_wav(str(path), RATE)
        pitch = self.pitch.process(str(path)).astype("float32")
        return audio.to(self.device), torch.from_numpy(pitch)[None].to(self.device)

    def run(self, folder, prompt, svc, dsp):
        import torch

        dry = np.fromfile(folder / "voice.f32", dtype="<f4")
        segments = json.loads((folder / "voice.f32.segments").read_text())
        cuts = json.loads((folder / "voice.f32.cuts").read_text())
        peak = float(np.max(np.abs(dry)))
        if not np.isfinite(peak) or peak <= 0:
            raise ValueError("Invalid dry CHIMERA signal")
        pcm = (dry * (0.891 / peak) * 32767).astype("int16")
        sf.write(folder / "target.wav", pcm, 48000, subtype="PCM_16")
        ref = resample_poly(pcm.astype(float) / 32768, 1, 2) * dsp["reference_gain"]
        ref = np.clip(np.floor(ref * 32768), -32768, 32767) / 32768
        if prompt not in self.prompts:
            self.prompts[prompt] = self.load(self.root / "prompts" / prompt)
        pw, pf = self.prompts[prompt]
        wave, guide = self.load(folder / "target.wav")
        if wave.shape[-1] != len(ref) or abs(guide.shape[-1] * HOP - len(ref)) > HOP:
            raise ValueError("Input guide and waveform are misaligned")
        raw = np.zeros_like(ref)
        for lead, start, end in chunks(len(ref), segments, cuts):
            if not any(s["t0"] * RATE < end and s["t1"] * RATE > start for s in segments):
                continue  # Nothing is sung here.
            torch.manual_seed(svc["seed"])
            np.random.seed(svc["seed"])
            with torch.inference_mode():
                converted, shift = self.model.infer(
                    pw,
                    wave[:, lead:end],
                    pf,
                    guide[:, lead // HOP : (end + HOP - 1) // HOP],
                    **{
                        k: svc[k]
                        for k in (
                            "auto_shift",
                            "pitch_shift",
                            "n_steps",
                            "cfg",
                            "use_fp16",
                        )
                    },
                )
            if shift != 0:
                raise ValueError("Unexpected SVC transposition")
            piece = converted.reshape(-1).float().cpu().numpy()
            if len(piece) != end - lead:
                raise ValueError("Invalid converted duration")
            raw[start:end] = piece[start - lead :]
        # Finish the joined take so that one gain applies to every piece.
        frames = (len(ref) + HOP - 1) // HOP
        result = finish(raw, guide[0, :frames].cpu().numpy(), ref, segments, dsp)
        output = resample_poly(result, 2, 1)[: len(dry)]
        output /= max(1.0, np.max(np.abs(output)) / 0.995)
        if len(output) != len(dry) or not np.isfinite(output).all() or not output.any():
            raise ValueError("Invalid finished take")
        output.astype("<f4").tofile(folder / "finished.f32")


def main():
    root = Path(os.environ["SOULX_ROOT"])
    if "--check" in sys.argv:
        verify(root)
        return
    device = os.environ["SOULX_DEVICE"]
    reply = sys.stdout
    with contextlib.redirect_stdout(sys.stderr):
        runtime = Converter(root, device)
        for line in sys.stdin:
            job = json.loads(line)
            runtime.run(Path(job["folder"]), job["prompt"], job["svc"], job["dsp"])
            print("ok", file=reply, flush=True)


if __name__ == "__main__":
    main()

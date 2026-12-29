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


def chunks(size, segments):
    """Prefer a rest on the 50 Hz timeline. Leave unbroken runs to SVC's splitter."""
    start = 0
    ends = []
    for a, b in itertools.pairwise(segments):
        if b["t0"] - a["t1"] >= 0.20:
            ends.append(round((a["t1"] + b["t0"]) * 25) * HOP)
    while size - start >= 30 * RATE:
        candidates = [e for e in ends if start + 10 * RATE <= e <= size - 2 * RATE]
        if not candidates:
            break
        end = max(
            (e for e in candidates if e < start + 30 * RATE), default=min(candidates)
        )
        yield start, end
        start = end
    yield start, size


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
        result = np.empty_like(ref)
        for start, end in chunks(len(ref), segments):
            torch.manual_seed(svc["seed"])
            np.random.seed(svc["seed"])
            gf = guide[:, start // HOP : (end + HOP - 1) // HOP]
            with torch.inference_mode():
                converted, shift = self.model.infer(
                    pw,
                    wave[:, start:end],
                    pf,
                    gf,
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
            raw = converted.reshape(-1).float().cpu().numpy().astype(float)
            local = [
                dict(s, t0=s["t0"] - start / RATE, t1=s["t1"] - start / RATE)
                for s in segments
                if start / RATE <= s["t0"] < end / RATE
            ]
            result[start:end] = finish(
                raw, gf[0].cpu().numpy(), ref[start:end], local, dsp
            )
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

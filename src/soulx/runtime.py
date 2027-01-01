"""Private local IPC. Model weights stay out of the API and ONNX process."""

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from src.chimera.composite import INDEX, PROMPTS

ROOT = Path(__file__).resolve().parents[2]
ASSETS = ROOT / "baked_soulx"


def wasm():
    import hashlib

    path = ASSETS / "chimera_sing.wasm"
    if hashlib.sha256(path.read_bytes()).hexdigest() != INDEX["sha256"][path.name]:
        raise ValueError("Wrong composite WASM release")
    return path


async def _launch():
    python = os.getenv(
        "SOULX_PYTHON", str(ROOT.parent / "soulx-svc-eval/venv/bin/python")
    )
    device = os.getenv("SOULX_DEVICE", "mps" if sys.platform == "darwin" else "cuda")
    if device not in ("mps", "cpu", "cuda"):
        raise ValueError("Unsupported SoulX device")
    env = {
        k: os.environ[k]
        for k in ("PATH", "HOME", "TMPDIR", "LD_LIBRARY_PATH", "CUDA_VISIBLE_DEVICES")
        if k in os.environ
    }
    env.update(
        SOULX_ROOT=str(ASSETS),
        SOULX_DEVICE=device,
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        PYTORCH_ENABLE_MPS_FALLBACK="1",
        PYTHONDONTWRITEBYTECODE="1",
    )
    return await asyncio.create_subprocess_exec(
        python,
        "-m",
        "src.soulx.inference",
        env=env,
        cwd=ROOT,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )


async def _stop(child):
    if child.returncode is None:
        try:
            child.kill()
        except ProcessLookupError:
            pass
    await child.wait()


class RenderPool:
    """FIFO admission per instance. Mixed mode and extra SVC slots require qualification."""

    def __init__(self, capacity):
        self.capacity = capacity
        self.svc_limit = int(os.getenv("SOULX_RENDER_SLOTS", "1"))
        if not 1 <= self.svc_limit <= capacity:
            raise ValueError("Invalid SOULX_RENDER_SLOTS")
        self.mixed = os.getenv("SOULX_MIXED_INFERENCE", "false").lower() == "true"
        self.turn = asyncio.Lock()
        self.changed = asyncio.Condition()
        self.active = [0, 0]
        self.idle = []

    @asynccontextmanager
    async def slot(self, composite):
        i = int(composite)
        async with self.turn, self.changed:
            await self.changed.wait_for(
                lambda: (
                    sum(self.active) < self.capacity
                    and (not i or self.active[i] < self.svc_limit)
                    and (self.mixed or not self.active[1 - i])
                )
            )
            if not i and not self.mixed and self.idle:
                await self.close()
            self.active[i] += 1
        try:
            yield
        finally:
            async with self.changed:
                self.active[i] -= 1
                self.changed.notify_all()

    async def close(self):
        while self.idle:
            await _stop(self.idle.pop())

    async def convert(self, folder, controls, watch=None):
        svc = controls["soulx"]
        job = {
            "folder": str(folder),
            "prompt": PROMPTS[svc["prompt_id"]],
            "svc": svc,
            "dsp": controls["dsp"],
        }
        child = self.idle.pop() if self.idle else None
        if child is None or child.returncode is not None:
            child = await _launch()
        try:
            child.stdin.write(json.dumps(job, allow_nan=False).encode() + b"\n")
            await child.stdin.drain()
            task = asyncio.create_task(child.stdout.readline())
            try:
                while not task.done():
                    await asyncio.wait([task], timeout=2)
                    if watch:
                        await watch(0.6)
                if task.result() != b"ok\n":
                    raise RuntimeError("SoulX conversion failed")
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        except BaseException:
            await _stop(child)
            raise
        self.idle.append(child)
        return folder / "finished.f32"

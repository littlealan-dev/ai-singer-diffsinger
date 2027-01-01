# Combined CHIMERA + SoulX singers

The [development manifest](../../env/voicebank_manifest.dev.json) enables four singers for English, German and Cantonese (`zh-yue`). The two rehearsal voices are retired from discovery. Their [fixture](../../tests/fixtures/chimera_pilot.json) keeps the earlier CPU path testable. The production manifest has no combined singers.

| Profile | VocalSet reference | Voice |
| --- | --- | --- |
| `chimera_soulx_soprano` | F8 | Female soprano |
| `chimera_soulx_alto` | F8 | Female alto with a different range and a German body blend |
| `chimera_soulx_tenor` | M5 | Male tenor |
| `chimera_soulx_bass` | M8 | Male bass with the tuned vocal tract, rounded vowels and deeper resonance |

## Cantonese

Use one Han character or Jyutping syllable per lyric note. Both modes use the same contextual readings and consonant corrections. Bass retains M8, its body shape, rounding and resonance, with the throat and lip offsets reserved for English and German.

The default `chimera.controls.cantonese_mode` is `non-tonal`. Set it to `tonal` for the calibrated tone 2 and 5 rises. Explicit Jyutping needs a tone digit in tonal mode. The worker applies the bend once at the vowel attack and lets CHIMERA fit it to the vowel. Held notes continue without another bend. Written pitch, transposition and vibrato remain independent.

## From quote to audio

Both engines share singer discovery, score selection, duration, quote confirmation, billing, dispatch, retry, cancellation and delivery. A Sing All order can mix engines across parts. One take is one synthesis job on the existing standard or premium worker.

1. Resolve the singer and language from the manifest. Apply engine defaults, singer defaults, language overrides and validated per-take changes in order. A relative edit may start from a compatible completed take. Quote and confirmation do no phonemization. A take reserves at least one credit, rounded up by its own engine rate. The provisional development rate is 60 seconds per credit.
2. The worker checks the dispatch route and frozen take. DiffSinger uses its existing MCP process. For a combined singer, Node loads the pinned CHIMERA WASM and generates the dry voice and phoneme timings together.
3. A worker-local Python subprocess runs SoulX against a pinned reference with transposition disabled. Hybrid Apple Metal runs the mel transform and vocoder on CPU. The worker images select CUDA. The model stays loaded for consecutive jobs while idle capacity permits.
4. Use the dry track to shape vowel resonance and guide Round 19 continuity repair. Preserve score alignment at 48 kHz with 400 ms pickup and 600 ms release. Publish only the completed take. Failures follow normal job settlement and refund handling.

## Style and limits

`engine_capabilities.chimera_soulx` defines ranges, descriptions, writability and release identifiers. Each singer can narrow the writable ranges. The current shared bounds are provisional across singers. The API checks sparse edits under `chimera.controls` and records changes for the quote. The singer reference, anatomy, conversion settings, pitch shift and repair thresholds are fixed for a take. Editable source and articulation controls include brightness and larynx offsets. The following four controls affect vowel colour without transposing the score.

| Control | Development range | Bass default |
| --- | --- | --- |
| `vowelRounding.amount` | 0–1.55 | 1.55 |
| `dsp.resonance.reference_strength` | 0–0.78 | 0.78 |
| `dsp.resonance.envelope_shift_down_fraction` | 0–0.14 | 0.14 |
| `dsp.resonance.low_weight_db` | 0–5 dB | 5 dB |

The other three profiles start these at zero. Resonance processing targets sustained voiced vowels between 65 and 450 Hz. A short or high passage may have little audible response. The Bass already uses the upper limits.

## Local setup

Use the project Python environment, Node 25.2.1, Rust 1.100.1 with wasm32-unknown-unknown and the pinned local SoulX checkout. The default staging paths match this development workspace. Override them with `--source` and `--prompts` if necessary. Run from the repository root.

```sh
sh src/chimera/build.sh --offline
python3 scripts/bake_soulx.py
SOULX_ROOT="$PWD/baked_soulx" ../soulx-svc-eval/venv/bin/python -m src.soulx.inference --check
cargo test --release --offline --locked --manifest-path src/chimera/wrapper/Cargo.toml
LLM_PROVIDER=none APP_ENV=test python -m pytest -q tests/test_chimera_soulx.py tests/test_soulx_continuity.py
LLM_PROVIDER=none python scripts/test_chimera_local.py
```

The last command uses a cached Firestore emulator with a private demo project on a free port and shuts it down. The tests use scripted replies and simulate conversion where appropriate. For manual local work use `SOULX_PYTHON` to select the separate inference environment if needed. Mac defaults to `SOULX_DEVICE=mps`. Set `cpu` explicitly for CPU-only testing. The development stack starts both regular workers without a separate CHIMERA service. Check local chat settings before starting the stack.

## Worker images and rollout

The API reads the release index and profile metadata without loading weights. Both GPU Dockerfiles copy `baked_soulx/` and install an isolated PyTorch environment. The [bundle index](bundle.json) pins the model, supporting files, upstream code, reference recordings and WASM. The staging script checks SHA-256. Rebuild and review the pin when changing the release. Keep assets out of Git. See [attribution](NOTICES.txt).

A private release must be staged before either cloud image build. The build recipes expect one object for each indexed path under `gs://<voicebank-bucket>/soulx/satb-candidate-v2/`. No runtime model download is required. The repository does not provision this mirror. Verify permissions for the release artifacts before publishing.

The development switches are `CHIMERA_SOULX_ENABLED`, `CHIMERA_SOULX_SING_ALL_ENABLED` and `CHIMERA_SOULX_VOCAL_CREDIT_DURATION_SECONDS`. Sing All uses dispatch transport. Leave the production catalog disabled until the CUDA images and resource limits have been qualified.

| Per worker instance | Standard L4 | Premium Blackwell |
| --- | ---: | ---: |
| DiffSinger configured slots | 1 | 4 |
| Initial combined slots | 1 | 1 |
| Combined target to benchmark | 1 | 4 |

The local premium worker has two total slots. First qualify same-engine workloads with `SOULX_RENDER_SLOTS` bounded by `MCP_GPU_WORKERS`. Then test mixed workloads using `SOULX_MIXED_INFERENCE=true`. By default different engines take turns within a worker instance. Separate instances still run independently. Check peak GPU memory, latency, sustained throughput, cancellation and audio alignment before raising either limit.

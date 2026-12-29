# SightSinger CHIMERA wrapper

For the active English and German SATB singers, see the [combined worker guide](../soulx/README.md). The rest of this document describes the archived CPU pilot and its regression fixtures.

## Archived internal pilot

The archived pilot fixture enables two rehearsal singers. `chimera_female_rehearsal` uses the pure female body with optional Alto fitting (G3–D5). `chimera_male_rehearsal` uses the pure male body with optional Bass fitting (E2–D4). Both sing at written pitch by default. The templates guide octave fitting only. Both profiles set held-vowel vibrato to 10 cents for practice, overriding the pinned CHIMERA [singing default of 35 cents](https://github.com/jamesondh/chimera-vocal-synth/blob/ee2eb0281ac72d1f1dda711ede810908f28b05dc/crates/chimera-cli/src/render.rs#L607). Background vibrato stays at its native default of 0 cents.

Both development singers offer English, German and Ecclesiastical Latin. English loads the pinned CHIMERA distribution’s CMUdict (see [its license](CMUDICT-LICENSE.txt)) in the CPU worker. Dictionary changes participate in the release digest.

For English only, the [Rust wrapper](wrapper/src/final_t.rs) coordinates a single word-final /t/ after a vowel before /n/ or /s/. Once CHIMERA has fitted the phrase to the notes, a local preview uses its articulator dynamics and the singer’s airway geometry to estimate how long the oral passage remains open. The wrapper fits a vocal-fold closure gesture to the available time. Before S, the target stays at full closure to suppress hiss as the tongue approaches the seal. Before N, the target scales with the predicted opening and the wrapper can delay the velum gesture to preserve a brief oral and nasal seal. Both adjustments preserve IPA and segment timings. Explicit velum edits and direct gesture automation take precedence. This estimate omits full acoustic simulation and preceding contact forces. Changing the CHIMERA pin requires rechecking gesture labels, control rate and timing against audio. Rebuild the WASM before restarting local readers and workers.

German and Ecclesiastical Latin use the SIG-247 rule readers. Spanish is exercised through a temporary test manifest. The readers have not had native-speaker sign-off.

The [SIG-247 evaluation](https://github.com/littlealan-dev/ai-singer-diffsinger/tree/00fc331084b9215268c7524f5e82c762d7da9db3/scripts/eval/sig247_chimera) supplied the SightSinger wrapper, JS reader and host conventions. Cargo pins the unmodified [CHIMERA engine](https://github.com/jamesondh/chimera-vocal-synth/tree/ee2eb0281ac72d1f1dda711ede810908f28b05dc) under the [MIT license](CHIMERA-LICENSE). The evaluation's named styles are excluded.

## Reproduce locally

Use the project Python environment, Node 25.2.1, Rust 1.100.1, the wasm32-unknown-unknown target and FFmpeg. From the repository root run

```sh
rustup target add wasm32-unknown-unknown
sh src/chimera/build.sh
cargo test --release --locked --manifest-path src/chimera/wrapper/Cargo.toml
APP_ENV=test LLM_PROVIDER=none KEEP_TEST_OUTPUT=0 python -m pytest -q tests/test_chimera.py tests/test_chimera_api.py
python scripts/test_chimera_local.py
```

The locked build prints a release manifest. Pass `--offline` when Cargo has the pinned dependencies cached. The final command needs Java 21 and the cached Firestore emulator 1.21.0. It starts its own emulator on a free loopback port using a unique demo project and tears it down on exit. The HTTP worker binds a second free local port. Chat fixtures use scripted responses.

## Local development scripts

After building the WASM bundle, add the following settings to `env/local.env` for a local rehearsal with static chat. The 60-second rate is for testing.

```sh
LLM_PROVIDER=static
CHIMERA_ENABLED=true
CHIMERA_WORKER_URL=http://127.0.0.1:8006
CHIMERA_VOCAL_CREDIT_DURATION_SECONDS=60
CHIMERA_SING_ALL_ENABLED=true
```

With the local Firebase emulators running, use `./scripts/start_all_dev.sh` and `./scripts/stop_all_dev.sh` from the repository root. The current stack scripts manage only the shared synthesis workers. Start and stop the archived CPU service separately for pilot fixtures. Firebase runs separately.

Use `./scripts/start_chimera_worker_dev.sh` and `./scripts/stop_chimera_worker_dev.sh` to manage just the worker. Check readiness with `curl -fsS http://127.0.0.1:8006/readyz` and inspect `logs/chimera_worker_dev.log` if startup fails.

## Internal configuration

Set these variables before starting the API and catalog readers. Restart readers after changes. The production manifest has no CHIMERA singer.

| Setting | Meaning |
| --- | --- |
| `APP_ENV` | Use `test`, `local`, `dev` or `development`. |
| `CHIMERA_ENABLED=true` | Enable discovery after checking the compiled engine and all 17 articulator limits and resting values. |
| `CHIMERA_VOCAL_CREDIT_DURATION_SECONDS` | Required positive integer. Tests use 60. No launch price has been chosen. DiffSinger keeps 30. |
| `CHIMERA_SING_ALL_ENABLED=true` | Separately enables Sing All with `SING_ALL_SINGING_TRANSPORT=dispatch`. Select a prepared single line with written lyrics. The shared runner loads the requested verse. |
| `CHIMERA_WORKER_URL` | Dedicated destination when using the backend's HTTP or Cloud Tasks transport. Keep this distinct from both GPU destinations. |
| `CHIMERA_TASKS_QUEUE`, `CHIMERA_WORKER_AUDIENCE` | Dedicated queue for Cloud Tasks and optional audience override. The worker uses existing synthesis caller authentication. |
| `SYNTHESIS_WORKER_ROLE=chimera` | CPU worker only. Enable the synthesis handler, use Firestore sessions and configure the same HTTP token on both sides for a local rehearsal. The role disables GPU MCP. |

`Dockerfile.chimera` has `planner` and `worker` targets using one compiled bundle. It is an internal image recipe. A separate HTTP worker also needs the existing synthesis dispatch settings. Keep production admission off. Disable discovery and new reservations first when rolling back. Drain accepted jobs with the matching runtime.

## Execution and evidence

Single-part and Sing All quotes use the selected score duration and the singer’s rate. The API validates the singer, language, pitch policy and controls at quote and confirmation. Relative changes can reference an owned completed take on the same score version. The stored `chimeraPlan` field contains resolved settings and pricing metadata. The shared runner selects the verse before dispatch, which freezes the score and its digest. The CPU worker verifies that score, projects the selected line, then phonemizes, plans and renders in one Node/WASM invocation per attempt. A pronunciation failure fails that take and releases its reservation. The 400 ms pickup and 600 ms release stay in the file and are excluded from vocal billing. Each take settles at its reserved unit.

The regression suite checks the German and Latin excerpts against the archived Alto and Tenor recordings. The following single-run measurements used written pitch, one fresh Node process per operation and the runtime files in an empty temporary directory. CPU seconds are normalized to one minute of output including padding. RSS is the largest child process observed so far on the local Mac.

| Fixture | Frames | Plan | First block | Render wall | CPU s/min | Peak RSS |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| German | 459429 | 89 ms | 266 ms | 2.95 s | 18.0 | 68.6 MiB |
| Ecclesiastical Latin | 528000 | 81 ms | 267 ms | 3.16 s | 17.5 | 71.2 MiB |

The clips are short. These measurements do not establish full-score capacity or pronunciation quality. Local tests cover authenticated HTTP delivery, a duplicate, stop during render, credit release, stale claims, a change of rate and mixed-rate exports. The four-part routing test uses mock dispatchers. Browser playback, the Docker build, real GPU delivery and private cloud infrastructure require separate verification.

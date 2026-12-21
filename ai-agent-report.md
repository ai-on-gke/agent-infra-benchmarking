# ComputeSDK Stealth Sandbox Benchmarks — Agent Handoff Report

## 1. Repository State & Critical Blocker (Fix First!)

- **Repository:** `agent-infra-benchmarking`
- **Current branch:** `integration/sandbox-stealth-benchmarks` (pushed to `origin/integration/sandbox-stealth-benchmarks`)
- **Base branch:** `main` at `125a319e` (*Run the ComputeSDK benchmarks from upstream instead of the fork, with the scale benchmark (#119)*)
- **Commits on this branch:**
  1. `e6cb33b` — Tier 1 stealth benchmarks (`burst-survival`, `rootfs`, `fs-io`, `os-capabilities`, `cpu-burst`, `burst-tti-1k`) + `run_computesdk.py` registry refactor + `withSubstrate()` helper
  2. `a1f2c26` — Tier 2 stealth benchmarks (`pause-resume`, `fs-api`) + `filesystem` and `pause`/`resume` implementation in `substrate.ts`
  3. `f74dfab` — Tier 3 stealth benchmarks (`cpu`, `ci-capabilities`, `oci-tti`, `criu`) + `computesdk-bench-ubuntu-rootfs` + `StartProcess` timeout forwarding in `substrate.ts`

### CRITICAL BLOCKER — Submodule Bump Not Yet Committed
`dependency-repos/computesdk-benchmarks` is still pinned in git at `f29bbb9143f27bf6252d5d0fe415ade9b24bc818` (from `main`). **That commit predates `benchmarks/stealth/sandbox/`!** All 12 stealth wrappers committed in `e6cb33b`–`f74dfab` were built and verified against upstream commit **`f5407e5d`** (`feat(sandbox): wire InstaBox into all sandbox benchmarks (#821)` on `https://github.com/computesdk/benchmarks` `master`), but the submodule pointer change was not staged in those commits.

**First step before running CI, Docker builds, or adding Tier 4/5:**
```bash
git -C dependency-repos/computesdk-benchmarks fetch origin master
git -C dependency-repos/computesdk-benchmarks checkout f5407e5d   # or origin/master (re-verify Dockerfile sed patches if newer)
git add dependency-repos/computesdk-benchmarks
git commit -m "Bump computesdk-benchmarks submodule for stealth sandbox benchmarks"
```
If updating past `f5407e5d`, verify that the two `grep`/`sed` patches in `benchmarking/computesdk-bench/image/Dockerfile` still match upstream:
1. `grep -qx '  bun typecheck' benchmarks/scripts/dax-benchmark.sh`
2. `grep -q 'artifacts-only mode: no claimed worker' benchmarks/scale/coordinator.ts`

Also verify `packageManager` in `dependency-repos/computesdk-benchmarks/package.json` still matches `pnpm@10.33.0` in `Dockerfile`.

---

## 2. Architecture & Integration Pattern

All ComputeSDK benchmarks share one pipeline:

1. **Scenario definition:** `benchmarking/scenarios/scenarios.yaml` defines cases with a `computesdk:` mapping.
2. **Scenario runner:** `benchmarking/scenario_runner/src/scenario_runner/benchmarks/computesdk.py`
   - `check_case()` validates keys (`KEYS`), enforces benchmark-specific constraints, and fills per-benchmark defaults (`DEFAULT_ITERATIONS`, `DEFAULT_CONCURRENCY`, `DEFAULT_ACTOR_CPU`, `DEFAULT_ACTOR_MEMORY`, `CPU_SIZES`).
   - `deploy_computesdk_workload()` deploys the `ate-env` namespace, `computesdk-workerpool` (`WorkerPool`, 1 worker per sandboxed node), `ate-env-api` (`Deployment` + `Service`), grants `editor` on atespace `ate-env` to `ate-env-api` and the runner KSA, and creates `ActorTemplate` `computesdk-template` (reusing it when unchanged with an existing golden snapshot).
   - `rootfs_image_for(benchmark)` selects `computesdk-bench-ubuntu-rootfs` for `oci-tti` and `computesdk-bench-rootfs` for everything else.
   - `run()` renders `benchmarking/computesdk-bench/manifests/runner-job.yaml`, injects Substrate API auth via `with_api_access()` (projected SA token at `/var/run/secrets/ateapi/token` + `servicedns-ca` ClusterTrustBundle), appends benchmark-specific env vars via `with_extra_env()` (`BURST_COUNT`, `IDLE_MS`, `BENCH_PAUSE_WAIT_MS`, `SUBSTRATE_CPU_SIZE`), raises pod limits to `8 CPU / 16Gi` and timeout to `7200s` for `HIGH_CONCURRENCY_BENCHMARKS` (`scale`, `burst-tti-1k`), streams logs, and in `finally` runs `reports.record_cleanup()` (deletes leftover actors in `ate-env` with a 16-thread pool), uploads Job + `ate-env-api` logs, and downloads reports from GCS.
3. **Runner container:** `benchmarking/computesdk-bench/image/Dockerfile`
   - Stage 1 builds `kubectl-ate` from `dependency-repos/substrate`.
   - Stage 2 (`node:22-bookworm`) copies `dependency-repos/computesdk-benchmarks` into `/app`, runs `pnpm install --frozen-lockfile`, copies `benchmarking/computesdk-bench/image/substrate` into `/app/substrate` (running `pnpm install --ignore-workspace --frozen-lockfile` there), applies the `dax` and `scale` `sed` patches, and sets entrypoint `python3 /app/run_computesdk.py`.
4. **Runner entrypoint:** `benchmarking/computesdk-bench/image/run_computesdk.py`
   - Registry `BENCHMARK_SPECS` maps each benchmark slug to its `substrate/<name>.bench.ts` wrapper, `results/.../latest.json` path, default iterations/concurrency, optional SVG command, optional `extra_artifact_dirs`, and `high_concurrency` tuning (`--max-old-space-size=12288`, `SUBSTRATE_SKIP_EGRESS_POLICY=1`, `SUBSTRATE_READY_TIMEOUT_MS`).
   - Runs `pnpm exec tsx packages/benchsdk-runner/dist/bin.js run <bench_file> --iterations <N> --concurrency <C> --provider <P> --dry-run` (except `scale`, which runs `pnpm exec tsx substrate/scale.ts` directly).
   - Copies `results.json`, extracts tabular metrics via `generate_stats_csv()` to `computesdk_stats.csv`, copies SVGs and `extra_artifact_dirs`, writes `run.json`, and uploads `/reports` to GCS.
5. **In-repo Substrate provider & wrappers:** `benchmarking/computesdk-bench/image/substrate/`
   - `substrate.ts`: implements `@computesdk/provider` `defineProvider()` talking to `ate-env-api` over insecure gRPC (`EnvironmentService`, `ProcessService`, `FileSystemService`) and to Substrate's Control API (`api.ate-system.svc:443`) over TLS+Bearer gRPC (`CreateActorEgressPolicy`, falling back to `kubectl-ate` only if `SUBSTRATE_API_ADDR` is unset, or skipped when `SUBSTRATE_SKIP_EGRESS_POLICY=1`).
   - `participant.ts`: exports `TEMPLATE`, `substrateParticipant()`, and `withSubstrate()`.
   - `proto/`: local copies of `ateenv/v1alpha/env.proto`, `ateenv/v1alpha/guest.proto`, and `substrate/ateapi/v1/egress.proto`. Note: `computesdk.py:check_protos()` **byte-compares** `image/substrate/proto/ateenv/v1alpha/{env,guest}.proto` against `dependency-repos/env/proto/ateenv/v1alpha/` and fails if they drift!

### Key Traps & Conventions Already Handled (Preserve These!)
- **`display.iterations` validation bug in `@benchsdk/runner@0.3.0`:** Upstream `sandbox-fs-io.bench.ts` and `sandbox-cpu-burst.bench.ts` attach `config.display.iterations = { defaultMetric: ... }` *after* calling `defineBenchmarkConfig()`, because `validateBenchmarkDisplayConfig()` only allows `['metrics', 'steps', 'overview', 'byStep']`. Always wrap upstream configs with `withSubstrate()` from `participant.ts`, which strips `display.iterations` before `defineBenchmarkConfig()` and re-attaches it afterward.
- **`FileSystemService` `/workspace` confinement:** `dependency-repos/env/guest/filesystem/service.go` confines `ReadFile` and `WriteFile` to `/workspace` (`DefaultWorkspace = "/workspace"`). Relative paths resolve under `/workspace`; absolute paths outside `/workspace` fail with `PermissionDenied`. For benchmarks using `resolveSnapshotDir()` (like `pause-resume`), pass `snapshotWorkdir: '/workspace'` on `substrateParticipant()`.
- **gRPC streaming `WriteFile` constraints:**
  - Must chunk payloads (currently `WRITE_CHUNK_BYTES = 256 * 1024`) to stay under gRPC's 4 MiB frame limit for payloads up to 128 MiB (~171 MiB base64 in `fs-api`).
  - Must handle writable stream backpressure (`drain`) to avoid OOM on 128 MiB files.
  - Must send at least 1 `WriteFileRequest` message even for 0-byte empty strings (guest rejects zero-message streams with `InvalidArgument`).
  - Deadline must be long enough for large transfers (`FS_TIMEOUT_MS = 300_000`).
- **Async `SuspendEnvironment`:** `ate-env-api`'s `SuspendEnvironment` calls Substrate `SuspendActor`, which may transition asynchronously through `ENVIRONMENT_STATUS_SUSPENDING`. `substrate.ts:pause()` polls `GetEnvironment` until `ENVIRONMENT_STATUS_SUSPENDED` or `ENVIRONMENT_STATUS_PAUSED` so `pauseMs` reflects real checkpoint completion and `resume()` never races an in-flight suspend.
- **Missing upstream `onComplete` writers:** Upstream `rootfs.bench.ts` and `cpu.bench.ts` do not define `onComplete`, so `image/substrate/rootfs.bench.ts` and `image/substrate/cpu.bench.ts` add `onComplete` hooks writing `results/sandbox_rootfs/latest.json` and `results/sandbox_cpu/latest.json`.
- **Multi-file upstream outputs:** Upstream `sandbox-fs-io.bench.ts` writes per-mode files (`results/sandbox_fs_io/{default,fsync,large}/latest.json`) and `sandbox-fs-api.bench.ts` writes per-size files (`results/sandbox_fs_api/{40k,1m,16m,64m,128m}/latest.json`). Our wrappers call `await upstream.onComplete?.(outcome)` and also write a combined `latest.json` at the parent directory so `run_computesdk.py` always copies a single `results.json`.
- **`runner-job.yaml` template compatibility:** `test_computesdk.py` renders `runner-job.yaml` with a fixed placeholder map. Keep benchmark-specific optional env vars injected via `computesdk.with_extra_env()` rather than adding required `${...}` placeholders to `runner-job.yaml`.
- **`test_cases.py` naming constraint:** `test_each_microvm_case_pairs_with_its_gvisor_case` checks any scenario ending in `-substrate-microvm` assuming it is a `locust` case. Do not name `computesdk` microVM scenarios `*-substrate-microvm`.

---

## 3. Complete Inventory of What Is Already Implemented

### All 15 Integrated ComputeSDK Benchmarks (`main` + Tiers 1–3)

| Tier | `benchmark` key | `scenarios.yaml` case(s) | Wrapper (`image/substrate/`) | Upstream file (`dependency-repos/computesdk-benchmarks/`) | Defaults (`iters`/`conc`, `cpu`/`mem`, `rootfs`, `nodes`) | Result JSON (`results/.../latest.json`) |
|---|---|---|---|---|---|---|
| Public | `burst-tti` | `burst-tti-100`, `burst-tti-6` | `tti.bench.ts` | `benchmarks/sandbox/tti.bench.ts` | 5/3 (100/100, 6/6), 2c/2Gi, node22, 10×c3-22 | `burst_tti/latest.json` (+ `burst_tti.svg`) |
| Public | `dax` | `dax` | `dax.bench.ts` | `benchmarks/sandbox/dax.bench.ts` | 1/1, 8c/16Gi, node22, 10×c3-22 | `sandbox-dax/latest.json` (+ `dax.svg`) |
| Public | `scale` | `scale-10` .. `scale-100000` | `scale.ts` | `benchmarks/scale/coordinator.ts` | N/N, 100m/256Mi, node22, 10×c3-22 → 120×c3-88 | `scale/latest.json` |
| **Tier 1** | `burst-survival` | `burst-survival` | `burst-survival.bench.ts` | `benchmarks/stealth/sandbox/sandbox-burst-survival.bench.ts` | 3/1 (`burst-count: 5`, `idle-ms: 60000`), 2c/2Gi, node22, 1×c3-22 | `sandbox_burst_survival/latest.json` |
| **Tier 1** | `rootfs` | `rootfs` | `rootfs.bench.ts` | `benchmarks/stealth/sandbox/rootfs.bench.ts` | 2/1, 2c/2Gi, node22, 1×c3-22 | `sandbox_rootfs/latest.json` |
| **Tier 1** | `fs-io` | `fs-io` | `fs-io.bench.ts` | `benchmarks/stealth/sandbox/sandbox-fs-io.bench.ts` | 3/1 (×3 modes: default/fsync/large), 2c/2Gi, node22, 1×c3-22 | `sandbox_fs_io/latest.json` |
| **Tier 1** | `os-capabilities` | `os-capabilities` | `os-capabilities.bench.ts` | `benchmarks/stealth/sandbox/os-capabilities.bench.ts` | 3/1, 2c/2Gi, node22, 1×c3-22 | `os_capabilities/latest.json` (+ `/reports/logs`) |
| **Tier 1** | `cpu-burst` | `cpu-burst` | `cpu-burst.bench.ts` | `benchmarks/stealth/sandbox/sandbox-cpu-burst.bench.ts` | 5/1, 1c/2Gi, node22, 1×c3-22 | `sandbox_cpu_burst/latest.json` |
| **Tier 1** | `burst-tti-1k` | `burst-tti-1k` | `burst-tti-1k.bench.ts` | `benchmarks/stealth/sandbox/sandbox-burst-tti-1k.bench.ts` | 1/1 (`burst-count: 1000`, `idle-ms: 60000`), 100m/256Mi, node22, 10×c3-22, 8c/16Gi runner | `sandbox_burst_tti_1k/latest.json` |
| **Tier 2** | `pause-resume` | `pause-resume` | `pause-resume.bench.ts` | `benchmarks/stealth/sandbox/sandbox-pause-resume.bench.ts` | 3/1 (opt `pause-wait-ms`), 2c/2Gi, node22, 1×c3-22 | `sandbox_pause_resume/latest.json` |
| **Tier 2** | `fs-api` | `fs-api` | `fs-api.bench.ts` | `benchmarks/stealth/sandbox/sandbox-fs-api.bench.ts` | 20/1 (4 rounds × 5 sizes), 2c/4Gi, node22, 1×c3-22 | `sandbox_fs_api/latest.json` |
| **Tier 3** | `cpu` | `cpu-small`, `cpu-medium`, `cpu-large`, `cpu-xlarge` | `cpu.bench.ts` | `benchmarks/stealth/sandbox/cpu.bench.ts` | 3/1 (`cpu-size`: small..xlarge → 1c/2G..8c/16G), node22, 1×c3-22 | `sandbox_cpu/latest.json` |
| **Tier 3** | `ci-capabilities` | `ci-capabilities-gvisor`, `ci-capabilities-microvm` | `ci-capabilities.bench.ts` | `benchmarks/stealth/sandbox/sandbox-ci-capabilities.bench.ts` | 1/1, 8c/16Gi, node22, 1×c3-22 (gVisor) or 1×c2-16+nested-virt (microVM) | `sandbox_ci_capabilities/latest.json` |
| **Tier 3** | `oci-tti` | `oci-tti` | `oci-tti.bench.ts` | `benchmarks/stealth/sandbox/oci-tti.bench.ts` | 5/1, 2c/2Gi, **ubuntu:24.04**, 1×c3-22 | `oci_tti/latest.json` |
| **Tier 3** | `criu` | `criu` | `criu.bench.ts` | `benchmarks/stealth/sandbox/sandbox-criu.bench.ts` | 1/1, 2c/4Gi, node22, **microvm** 1×c2-16+nested-virt | `sandbox_criu/latest.json` |

### Provider Capabilities Implemented in `image/substrate/substrate.ts`
- `sandbox.create`, `getById`, `list` (process-local map), `destroy`, `getInfo`, `getUrl` (throws: no HTTP routing)
- `sandbox.runCommand`: merges `options?.env` on top of `sandbox.env`; forwards `options?.timeout` to `StartProcessRequest.timeout` (`google.protobuf.Duration`) in addition to gRPC call deadline
- `sandbox.pause`: `EnvironmentService.SuspendEnvironment` + poll `GetEnvironment` until `SUSPENDED`/`PAUSED` (120s default timeout, overridable via `SUBSTRATE_PAUSE_TIMEOUT_MS`)
- `sandbox.resume`: `waitAwake()` (`ProcessService.GetProcess` probe returning `NOT_FOUND`) returning the same sandbox handle
- `sandbox.filesystem`:
  - `readFile` / `writeFile` via streaming gRPC `FileSystemService` (256 KiB chunks, backpressure, 300s deadline)
  - `mkdir` / `exists` / `remove` / `readdir` via shell-quoted `runCommand`

### What Was Verified vs. Not Yet Verified
- **Verified locally:**
  - `compileall` + all **246 unit tests** in `benchmarking/scenario_runner/tests` pass.
  - `scenario_runner.cli.cases` expands and validates every new scenario.
  - Local Docker builds of both `computesdk-bench-runner` and `computesdk-bench-ubuntu-rootfs` succeeded against submodule commit `f5407e5d`.
  - In-container `tsx` import checks verified all 14 `.bench.ts` wrappers pass `defineBenchmarkConfig` validation with `substrate` as first participant.
  - In-container mock gRPC `ate-env-api` server tested `substrate.ts` end-to-end (`create`, multi-chunk 700 KiB + 0-byte `writeFile`/`readFile`, `mkdir`/`exists`/`remove`, `options.env`, async `pause()` polling, `resume()` waking same `sandboxId`, `destroy`).
  - Verified `computesdk-bench-ubuntu-rootfs` `/etc/os-release` satisfies `oci-tti`'s `markerVerified()`.
- **NOT yet verified on a live GKE cluster:**
  - None of the Tier 1–3 scenarios have been executed against a live Substrate GKE cluster yet. Things specifically worth verifying on a live run:
    1. `fs-api` at 64 MiB and 128 MiB (~171 MiB base64 string): verify gVisor overlayfs/memory doesn't OOM inside the 4 GiB actor or runner pod (4 GiB limit). If runner pod OOMs on 128 MiB base64 + read-back, raise `fs-api` runner pod memory limit (e.g. via `with_scale_resources` or a dedicated limit) and `NODE_OPTIONS=--max-old-space-size=6144`.
    2. `cpu`: verify `nproc` inside gVisor/Substrate actors reports the cgroup CPU quota (1/2/4/8) rather than host vCPUs (22 on `c3-standard-22`), or note over-reporting in results.
    3. `ci-capabilities`: expect `deadline` check to fail (Substrate actors have no TTL auto-termination); verify `dockerd` / `docker_*` behavior on `ci-capabilities-microvm` vs `ci-capabilities-gvisor`, and verify rootfs free disk satisfies the `14,000 MiB` `sizing` floor.
    4. `criu` on `microvm`: verify kernel `CONFIG_CHECKPOINT_RESTORE` (`/proc/sys/kernel/ns_last_pid`), effective caps (`CAP_SYS_PTRACE`, `CAP_SYS_ADMIN`|`CAP_CHECKPOINT_RESTORE`), and CRIU package installation inside `computesdk-bench-rootfs`.
    5. `pause-resume`: verify real `SuspendEnvironment` → `waitAwake()` preserves `/workspace/bench-pause-resume-*` files across checkpoint/restore.

---

## 4. What Still Needs to Be Implemented

### Priority 0 — Immediate Maintenance
1. **Commit the `dependency-repos/computesdk-benchmarks` submodule bump** to `f5407e5d` (or latest `master` after checking Dockerfile patches).
2. **Smoke-test Tiers 1–3 on a live dev cluster** (`./benchmarking/tools/run --dev-infra <name> --scenario <case>`), starting with `burst-survival`, `rootfs`, `pause-resume`, `fs-api`, `oci-tti`, `cpu-xlarge`, `ci-capabilities-microvm`, and `criu`.

---

### Priority 1 — Tier 4: `sandbox-soak` (Operational / Stateful Runner Changes)

- **Upstream files:**
  - `dependency-repos/computesdk-benchmarks/benchmarks/stealth/sandbox/sandbox-soak.bench.ts`
  - `dependency-repos/computesdk-benchmarks/benchmarks/stealth/sandbox/sandbox-soak.ts`
  - `dependency-repos/computesdk-benchmarks/benchmarks/stealth/sandbox/sandbox-soak-legacy-results.ts`
- **How upstream works:**
  - Tests 24-hour durability of a **single** sandbox across repeated ~6-hour "shifts" (`SOAK_EPOCH_MS = 24h`, `SOAK_SHIFT_MS = 6h`, `SOAK_CHECK_INTERVAL_MS = 60s`).
  - Launches a detached hash-chain writer script (`soak-writer.sh`) inside the sandbox appending `<N> <unix_ts> <sha256(prev)>` every ~1s to `<workdir>/soak-chain.log`.
  - Persists per-provider state in `results/sandbox_soak/state/<provider>.json` (`sandboxId`, `workdir`, `epochStartedAt`, `verifiedLines`, `headHash`, `headTs`, `orphanedSandboxIds`, counters).
  - On each shift: loads state → runs 24h `day-check` via `compute.sandbox.getById(state.sandboxId)` verifying same `sandboxId` and every line appended since last shift → rolls over if age >= 24h → otherwise reattaches and runs 60s check loop for the full shift window → saves state **WITHOUT destroying the sandbox**.
  - Writes `results/sandbox_soak/latest.json`.
  - Note: `sandbox-soak.bench.ts` uses `compute.sandbox.getById()`, `compute.sandbox.destroy(id)` (by id, already implemented in `substrate.ts`!), `sandbox.filesystem.writeFile()` (with `runCommand` base64 fallback), and `sandbox.runCommand()`. **No new `ate-env-api` RPCs are needed.**
- **Why it does not fit the current ephemeral runner out of the box (4 gaps to solve):**
  1. **Ephemeral clusters destroy the test subject:** `scenario_runner` creates and tears down a cluster per run unless run with `--dev-infra` (persistent cluster).
  2. **Post-run cleanup kills the soak sandbox:** `computesdk.py:run()` unconditionally calls `reports.record_cleanup(cluster, COMPUTESDK_ATESPACE, ...)` in `finally`, which deletes **all** leftover actors in `ate-env`. For `soak`, `record_cleanup` MUST be skipped (or filtered) so the soak sandbox stays alive between shifts!
  3. **State file persistence:** The runner Job pod filesystem is ephemeral, so `results/sandbox_soak/state/substrate.json` disappears when the Job finishes. `run_computesdk.py` needs to download `state/substrate.json` from a stable GCS object path (e.g. `gs://<REPORT_BUCKET>/<REPORT_PREFIX>/soak-state/<case>/substrate.json`) *before* launching `@benchsdk/runner`, and upload the updated `state/substrate.json` back to GCS *after* the shift completes (even on failure/SIGTERM, so `orphanedSandboxIds` are never lost).
  4. **Shift duration & Job timeout:** A full 6h shift exceeds `WAIT_TIMEOUT_SECS` (3600s) and `SCALE_WAIT_TIMEOUT_SECS` (7200s). Need either:
     - **Short smoke mode:** check if `sandbox-soak.ts` supports env overrides for shift/epoch duration (inspect `SOAK_SHIFT_MS` / `SOAK_EPOCH_MS` in `sandbox-soak.ts`), add `soak-shift-ms` / `soak-epoch-ms` options in `computesdk.py`, and run a short 5–15 min smoke shift in `scenarios.yaml`.
     - **Production 24h soak mode:** raise Job wait timeout (e.g., `25200s` = 7h), schedule recurring runs against a persistent cluster (`--dev-infra`), persist `state/substrate.json` in GCS, and skip `record_cleanup()`.
- **Files to touch for Tier 4:**
  - Add `benchmarking/computesdk-bench/image/substrate/soak.bench.ts` (wrapping `sandbox-soak.bench.ts` with `withSubstrate()`, check `snapshotWorkdir: '/workspace'` and `resolveWorkdir`).
  - Update `run_computesdk.py`: add `soak` spec, GCS state download/upload hook, CSV extractor (`uptime_pct`, `integrity_pct`, `coverage_pct`, `pause_gaps`, `restarts`, `writer_restarts`, `same_sandbox_violations`, `soak_age_hours`, `day_check`).
  - Update `computesdk.py`: add `soak`, skip `record_cleanup` when `benchmark == "soak"`, set appropriate timeout, pass state GCS path / shift overrides via `with_extra_env()`.
  - Update `scenarios.yaml`, `README.md`, and `test_computesdk.py`.

---

### Priority 2 — Tier 5A: Snapshot Artifact Suite (5 Benchmarks — Blocked on `ate-env-api` / Substrate)

- **Upstream files:**
  1. `dependency-repos/computesdk-benchmarks/benchmarks/stealth/sandbox/sandbox-snapshot.bench.ts` — create → write marker → snapshot → verify source alive → destroy source → downtime → restore new box from snapshot → verify marker.
  2. `dependency-repos/computesdk-benchmarks/benchmarks/stealth/sandbox/filesystem-snapshot.bench.ts` — same lifecycle with multiple populated files (`SUITE_CONFIG.fileCount` × `fileSizeBytes`) and byte-for-byte verification.
  3. `dependency-repos/computesdk-benchmarks/benchmarks/stealth/sandbox/sandbox-fidelity.bench.ts` — same lifecycle testing 9 fidelity dimensions: `fileText`, `fileLarge` (256 KiB), `executable` (`chmod +x` script), `symlink`, `isolationOverwrite` & `isolationDelete` (post-snapshot mutations on live source must NOT leak into restored box), plus informational `tmpfs`, `package` (`npm i is-number`), `processAlive` (detached heartbeat loop).
  4. `dependency-repos/computesdk-benchmarks/benchmarks/stealth/sandbox/sandbox-snapshot-fanout.bench.ts` — create 1 snapshot → restore N concurrent new sandboxes from that same snapshot ID → verify all clones.
  5. `dependency-repos/computesdk-benchmarks/benchmarks/stealth/sandbox/sandbox-heavy-snapshot.bench.ts` — snapshot + restore with heavy filesystem/memory state.
- **Shared upstream helpers to read before implementing:**
  - `dependency-repos/computesdk-benchmarks/benchmarks/stealth/src/util/snapshot.ts`
  - `dependency-repos/computesdk-benchmarks/benchmarks/stealth/sandbox/snapshot-compute.ts`
  - `dependency-repos/computesdk-benchmarks/benchmarks/stealth/src/util/snapshot-matrix.ts`
- **Strict contract required by all 5 benchmarks:**
  1. `compute.snapshot` must implement:
     - `create(sandboxId, { name?, scope? }) -> Promise<{ id: string }>`
     - `delete(snapshotId) -> Promise<void>`
     - Optional `list?`, `waitUntilReady?`, `capabilities?: SnapshotCapabilities` (`{ scope, memory, destroysSource, source: 'kept', fork: true, readiness }`).
  2. **Box-identity snapshots are explicitly rejected as failures:** If `snapshot.id === sandbox.sandboxId`, `sandbox-snapshot.bench.ts` and `sandbox-fidelity.bench.ts` throw `'box-identity snapshot (pause/resume) is not create+restore'`. You **cannot** fake this using `SuspendEnvironment`.
  3. **Live source integrity check (`source-check`):** Before snapshotting, the benchmark starts a heartbeat loop inside the source sandbox (`startSourceHeartbeat`). After `snapshot.create()` returns, `checkSourceIntact()` verifies the source sandbox is still running and measures `snapshotFreezeMs`. A snapshot operation that kills or stops the source fails with `SOURCE_STOPPED_CODE`.
  4. **Restore creates a NEW sandbox:** `compute.sandbox.create({ ...sandboxOptions, snapshotId })` (via `buildRestoreOptions()` in `snapshot.ts`) must instantiate a fresh actor from the snapshot artifact even after the source sandbox has been destroyed, and multiple sandboxes must be creatable concurrently from the same `snapshotId` (for `fanout`).
- **Current gap in Substrate / `ate-env-api`:**
  - `dependency-repos/env/proto/ateenv/v1alpha/env.proto` currently only has `CreateEnvironment`, `GetEnvironment`, `SuspendEnvironment`, and `DeleteEnvironment`.
  - There are no RPCs to capture a named, reusable snapshot artifact from a live actor while keeping it running, delete that snapshot artifact, or instantiate new actors from a snapshot ID.
- **Implementation steps once `ate-env-api` / Substrate adds snapshot-fork RPCs:**
  1. Update `dependency-repos/env` submodule and copy updated `env.proto` / `guest.proto` into `benchmarking/computesdk-bench/image/substrate/proto/ateenv/v1alpha/` (required by `computesdk.py:check_protos()`).
  2. Implement `methods.snapshot` (`create`, `list`, `delete`, `capabilities`, `waitUntilReady?`) in `image/substrate/substrate.ts`, and handle `options?.snapshotId` in `methods.sandbox.create`.
  3. Add 5 thin wrappers in `image/substrate/` (`snapshot.bench.ts`, `filesystem-snapshot.bench.ts`, `fidelity.bench.ts`, `snapshot-fanout.bench.ts`, `heavy-snapshot.bench.ts`) passing `snapshotWorkdir: '/workspace'`.
  4. Register all 5 in `run_computesdk.py`, `computesdk.py`, `scenarios.yaml`, `README.md`, and `test_computesdk.py`.

---

### Priority 3 — Tier 5B: `sandbox-volumes` (Blocked on `ate-env-api` / Substrate)

- **Upstream files:**
  - `dependency-repos/computesdk-benchmarks/benchmarks/stealth/sandbox/volumes.bench.ts`
  - `dependency-repos/computesdk-benchmarks/benchmarks/stealth/sandbox/volumes-adapters.ts`
- **Strict contract required:**
  1. Independent persistent volume CRUD via `compute.volume.{create,get,list,delete}` (`VolumeMethods` in `@computesdk/provider`).
  2. Either create-time mounting (`compute.sandbox.create({ volumes: [{ volume, mountPath }] })`) or runtime mounting (`sandbox.attachVolume(volume, mountPath)` / `detachVolume`).
  3. Cross-sandbox persistence: write data to `/mnt/bench-volume` in Sandbox A → destroy Sandbox A → mount the **same** volume into Sandbox B → verify data survived + run sequential/small-file/POSIX I/O tests.
  4. Provider registration in `volumes-adapters.ts` (`getVolumeAdapter('substrate')`) — note `adapters` is currently module-private in `volumes-adapters.ts` (not exported), so either register Substrate upstream or patch/wrap `volumes.bench.ts` accordingly.
- **Current gap in Substrate / `ate-env-api`:**
  - Substrate's `actor-durable-dirs` is scoped to a single actor's lifecycle/checkpoint (and backed by memory on gVisor), not an independently created/deleted volume mountable across distinct sandboxes.
  - Once Substrate + `ate-env-api` expose detachable persistent volumes, implement `methods.volume` + `volumes` create option (or `attachVolume`/`detachVolume`) in `substrate.ts` and wire `volumes` into the runner.

---

### Optional Extra Upstream Benchmark Not Yet Inspected
- `dependency-repos/computesdk-benchmarks/benchmarks/stealth/sandbox/sandbox-reliability.bench.ts` (+ `sandbox-reliability.providers.ts`): exists in upstream `benchmarks/stealth/sandbox/` (note: listed under the **Reliability** tab on `computesdk.com/benchmarks`, not the 16 **Sandboxes** stealth benchmarks). Inspect it before deciding whether to include it; it likely follows a scheduled/periodic uptime probe model similar to `soak`.

---

## 5. Validation Commands for the Next Agent

Run these after every change (all commands from repo root):

```bash
# 1. Python syntax & full scenario-runner unit test suite (246 tests currently)
./benchmarking/tools/python -m compileall -q benchmarking/scenario_runner/src benchmarking/computesdk-bench/image/run_computesdk.py
./benchmarking/tools/python -m unittest discover -s benchmarking/scenario_runner/tests -t benchmarking/scenario_runner

# 2. Verify scenarios.yaml expansion for all computesdk cases
./benchmarking/tools/python -m scenario_runner.cli.cases \
  burst-tti dax scale \
  burst-survival rootfs fs-io os-capabilities cpu-burst burst-tti-1k \
  pause-resume fs-api \
  cpu ci-capabilities oci-tti criu

# 3. Build runner & Ubuntu rootfs images locally (requires submodule at f5407e5d+)
docker build \
  -f benchmarking/computesdk-bench/image/Dockerfile \
  --build-context computesdk-benchmarks=dependency-repos/computesdk-benchmarks \
  --build-context substrate=dependency-repos/substrate \
  -t local/computesdk-bench-runner:test \
  benchmarking/computesdk-bench/image

docker build \
  -f benchmarking/computesdk-bench/rootfs-ubuntu/Dockerfile \
  -t local/computesdk-bench-ubuntu-rootfs:test \
  benchmarking/computesdk-bench/rootfs-ubuntu

# 4. In-container smoke check: import every wrapper & verify defineBenchmarkConfig
docker run --rm --entrypoint bash local/computesdk-bench-runner:test -c 'cat > /app/substrate/_verify.mts << "EOF"
const files = [
  "./tti.bench.ts", "./dax.bench.ts",
  "./burst-survival.bench.ts", "./rootfs.bench.ts", "./fs-io.bench.ts",
  "./os-capabilities.bench.ts", "./cpu-burst.bench.ts", "./burst-tti-1k.bench.ts",
  "./pause-resume.bench.ts", "./fs-api.bench.ts",
  "./cpu.bench.ts", "./ci-capabilities.bench.ts", "./oci-tti.bench.ts", "./criu.bench.ts",
];
for (const f of files) {
  const m = await import(f);
  if (m.config.participants[0]?.name !== "substrate" || typeof m.task !== "function") {
    throw new Error(`Invalid wrapper: ${f}`);
  }
  console.log("OK", f, m.config.benchmarkSlug);
}
EOF
pnpm exec tsx /app/substrate/_verify.mts'
```

---

## 6. Key File Map

- `benchmarking/scenarios/scenarios.yaml` — all scenario definitions & variants
- `benchmarking/scenario_runner/src/scenario_runner/benchmarks/computesdk.py` — case validation, workload/template deployment, Job rendering & lifecycle
- `benchmarking/scenario_runner/src/scenario_runner/benchmarks/ate_env.py` — `ate-env-api` deployment & access policy helpers
- `benchmarking/scenario_runner/tests/test_computesdk.py` — unit tests for `computesdk.py`, `run_computesdk.py`, `ate_env.py`, and `scenarios.yaml`
- `benchmarking/computesdk-bench/images.json` — image build definitions (`computesdk-bench-runner`, `computesdk-bench-rootfs`, `computesdk-bench-ubuntu-rootfs`)
- `benchmarking/computesdk-bench/manifests/runner-job.yaml` — Kubernetes Job & RBAC template
- `benchmarking/computesdk-bench/image/Dockerfile` — runner container build
- `benchmarking/computesdk-bench/image/run_computesdk.py` — runner entrypoint, `BENCHMARK_SPECS` registry, CSV extractor, GCS uploader
- `benchmarking/computesdk-bench/image/substrate/substrate.ts` — Substrate ComputeSDK provider (`EnvironmentService`, `ProcessService`, `FileSystemService`, `Control.CreateActorEgressPolicy`, `pause`/`resume`)
- `benchmarking/computesdk-bench/image/substrate/participant.ts` — `substrateParticipant()` and `withSubstrate()` helper
- `benchmarking/computesdk-bench/image/substrate/*.bench.ts` & `scale.ts` — per-benchmark wrappers
- `benchmarking/computesdk-bench/rootfs/Dockerfile` — default Node 22 sandbox rootfs (with `libnochown.so` preload for gVisor)
- `benchmarking/computesdk-bench/rootfs-ubuntu/Dockerfile` — stock Ubuntu 24.04 rootfs for `oci-tti`
- `benchmarking/computesdk-bench/README.md` — benchmark documentation and CLI examples
- `dependency-repos/computesdk-benchmarks` — upstream ComputeSDK benchmarks submodule (**needs commit bumping to `f5407e5d`+**)
- `dependency-repos/env` — `ate-env-api` / `ate-env-guest` source and canonical protos (`env.proto`, `guest.proto`)

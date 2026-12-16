# ComputeSDK Benchmarks (burst_TTI, DAX & Scale)

This suite integrates the `burst_TTI`, `DAX`, and `Scale` benchmarks from ComputeSDK into the scenario-runner infrastructure.

---

## 1. Workloads

### Burst TTI (`benchmarks/sandbox/tti.bench.ts`)
Measures sandbox cold start and Time to Interactive under concurrent load:
- Creates a sandboxed environment in Substrate via `ate-env-api` (`EnvironmentService.CreateEnvironment`).
- Attaches an egress policy via Substrate's `Control.CreateActorEgressPolicy` API (falling back to `kubectl-ate`) and wakes the actor in parallel (`ProcessService.GetProcess` probe).
- Runs the first command (`node -v`) over gRPC `ProcessService` (`guest.proto`).
- Measures `ttiMs` across iterations and concurrency levels, and generates `burst_tti.svg`.

### Heavy Real-World Build Workload - DAX (`benchmarks/sandbox/dax.bench.ts`)
Runs the full OpenCode build and compilation workflow inside a cold sandbox:
- Prepares environment and detects architecture.
- Clears package caches.
- Downloads Bun.
- Unpacks Bun.
- Clones OpenCode git repository.
- Runs `bun install` for workspace dependencies.
- Runs multi-project TypeScript typechecking (`bun typecheck`).
- Measures phase latencies, disk space consumption deltas, and generates `dax.svg`.

### Concurrent Scale & Residency (`benchmarks/scale/coordinator.ts`)
Measures simultaneous mass creation, peak concurrent residency, liveness under load, and coordinated teardown:
- Fires `concurrency` sandbox creations simultaneously at `t=0` (no stagger).
- Runs an initial readiness check (`node -v`) on every created sandbox while holding all survivors alive.
- Holds all surviving sandboxes concurrently for `pause-ms` (`LIFECYCLE_PAUSE_MS`).
- Re-runs `node -v` as a post-pause liveness check to distinguish `success` from `partial` (died mid-hold), then destroys all survivors in a coordinated wave.
- Records allocate/readiness/TTI latency distributions, status histograms, submission-order segments, 1 Hz concurrency timeline, and coordinator process metrics.

---

## 2. Running Scenarios

### On a Dev Infra (reusing an existing cluster)
```bash
./benchmarking/tools/run --dev-infra computesdk-dev --scenario burst-tti-100
./benchmarking/tools/run --dev-infra computesdk-dev --scenario burst-tti-6
./benchmarking/tools/run --dev-infra computesdk-dev --scenario dax
./benchmarking/tools/run --dev-infra computesdk-dev --scenario scale-10
./benchmarking/tools/run --dev-infra computesdk-dev --scenario scale-100
./benchmarking/tools/run --dev-infra computesdk-dev --scenario scale-1000
./benchmarking/tools/run --dev-infra computesdk-dev --scenario scale-10000
./benchmarking/tools/run --dev-infra computesdk-dev --scenario scale-100000
```

---

## 3. Artifacts and Reports

Results are collected and saved to `reports/<run-id>/<case>/<provider>-<benchmark>/`:
- `results.json`: Raw benchmark outputs (`latest.json` from `burst_tti`, `sandbox-dax`, or `scale`).
- `computesdk_stats.csv`: Tabular summary metrics for reporting and comparisons.
- `burst_tti.svg` / `dax.svg`: Visual leaderboard charts (for `burst-tti` and `dax`).
- `runner.log`: Full stdout/stderr stream from `@benchsdk/runner` or `benchmarks/scale/coordinator.ts`.
- `run.json`: Run metadata, commit provenance, and cluster configuration.

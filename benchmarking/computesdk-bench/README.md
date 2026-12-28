# ComputeSDK Benchmarks (burst_TTI, DAX, Scale & Stealth)

This suite integrates the `burst_TTI`, `DAX`, `Scale`, and Stealth sandbox benchmarks from upstream ComputeSDK into the scenario-runner infrastructure.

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

### Tier 1 Stealth Sandbox Benchmarks (`benchmarks/stealth/sandbox/`)
All Tier 1 stealth suites use the standard `create` → `runCommand` → `destroy` provider surface and are wrapped in `image/substrate/`:
- **Burst Survival** (`burst-survival` / `sandbox-burst-survival.bench.ts`): creates a burst of sandboxes (`burst-count`, default 5), holds them idle (`idle-ms`, default 60s), verifies liveness on all survivors, and destroys them.
- **Rootfs** (`rootfs` / `rootfs.bench.ts`): measures root disk sequential write/read throughput (256 MiB), 100×64 KiB small-file ops, and POSIX capability probes (`append`, `rename`, `symlink`, `chmod`, `flock`).
- **Filesystem I/O** (`fs-io` / `sandbox-fs-io.bench.ts`): runs an in-sandbox `node:sqlite` benchmark across `default` (WAL), `fsync` (`synchronous=FULL`), and `large` (50k-row) phases.
- **OS Capabilities** (`os-capabilities` / `os-capabilities.bench.ts`): runs `docker-preflight.sh` to probe namespaces, cgroups, devices, overlayfs, sysctls, Linux capabilities, syscalls, and egress reachability.
- **CPU Burst** (`cpu-burst` / `sandbox-cpu-burst.bench.ts`): over-tasks a 1 vCPU / 2 GiB sandbox with worker threads to measure CPU delivery and burst headroom.
- **Burst TTI 1k** (`burst-tti-1k` / `sandbox-burst-tti-1k.bench.ts`): launches 1,000 sandboxes in one concurrent wave, runs `node -v`, holds the full fleet for 60s, checks liveness across all boxes, and tears them down.

### Tier 2 Stealth Sandbox Benchmarks (`benchmarks/stealth/sandbox/`)
These use Substrate's `SuspendEnvironment` (`pause`/`resume`) and streaming `FileSystemService` (`filesystem`) RPCs wired into `image/substrate/substrate.ts`:
- **Pause Resume** (`pause-resume` / `sandbox-pause-resume.bench.ts`): creates a sandbox, writes a marker file under `/workspace`, suspends the running actor (`SuspendEnvironment`), resumes the same actor, and verifies the marker and box identity survived.
- **Filesystem API Throughput** (`fs-api` / `sandbox-fs-api.bench.ts`): sweeps write/read/verify/delete across 40 KiB, 1 MiB, 16 MiB, 64 MiB, and 128 MiB payloads (4 rounds × 5 sizes = 20 tasks) over gRPC `FileSystemService`.

### Tier 3 Stealth Sandbox Benchmarks (`benchmarks/stealth/sandbox/`)
- **CPU** (`cpu-small` / `cpu-medium` / `cpu-large` / `cpu-xlarge` / `cpu.bench.ts`): measures single-core and all-core SHA-256 throughput per market size tier (`1c/2G` through `8c/16G`), deploying `computesdk-template` at each variant's exact CPU/memory limits.
- **CI Capabilities** (`ci-capabilities-gvisor` / `ci-capabilities-microvm` / `sandbox-ci-capabilities.bench.ts`): probes exec semantics (including per-command `env` and timeout), `getById` reconnect, concurrent/detached exec, egress, git, 4c/8G/16G floor, `dockerd` + container checks, and instance deadline.
- **OCI Boot TTI** (`oci-tti` / `oci-tti.bench.ts`): measures create → `cat /etc/os-release` on the stock `ubuntu:24.04` rootfs (`computesdk-bench-ubuntu-rootfs`).
- **CRIU** (`criu` / `sandbox-criu.bench.ts`): probes in-guest CRIU dump/restore and cross-box restore on `microvm` (gVisor does not support CRIU).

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
./benchmarking/tools/run --dev-infra computesdk-dev --scenario burst-survival
./benchmarking/tools/run --dev-infra computesdk-dev --scenario rootfs
./benchmarking/tools/run --dev-infra computesdk-dev --scenario fs-io
./benchmarking/tools/run --dev-infra computesdk-dev --scenario os-capabilities
./benchmarking/tools/run --dev-infra computesdk-dev --scenario cpu-burst
./benchmarking/tools/run --dev-infra computesdk-dev --scenario burst-tti-1k
./benchmarking/tools/run --dev-infra computesdk-dev --scenario pause-resume
./benchmarking/tools/run --dev-infra computesdk-dev --scenario fs-api
./benchmarking/tools/run --dev-infra computesdk-dev --scenario cpu-xlarge
./benchmarking/tools/run --dev-infra computesdk-dev --scenario ci-capabilities-gvisor
./benchmarking/tools/run --dev-infra computesdk-dev --scenario ci-capabilities-microvm
./benchmarking/tools/run --dev-infra computesdk-dev --scenario oci-tti
./benchmarking/tools/run --dev-infra computesdk-dev --scenario criu
```

---

## 3. Artifacts and Reports

Results are collected and saved to `reports/<run-id>/<case>/<provider>-<benchmark>/`:
- `results.json`: Raw benchmark outputs (`latest.json` from `burst_tti`, `sandbox-dax`, or `scale`).
- `computesdk_stats.csv`: Tabular summary metrics for reporting and comparisons.
- `burst_tti.svg` / `dax.svg`: Visual leaderboard charts (for `burst-tti` and `dax`).
- `runner.log`: Full stdout/stderr stream from `@benchsdk/runner` or `benchmarks/scale/coordinator.ts`.
- `run.json`: Run metadata, commit provenance, and cluster configuration.

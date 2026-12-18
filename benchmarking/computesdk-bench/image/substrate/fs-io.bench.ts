// Upstream's Sandbox Filesystem I/O stealth benchmark, with Substrate added.
// Upstream writes one latest.json per mode (default/fsync/large); this wrapper
// also writes a combined results/sandbox_fs_io/latest.json for the runner.
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import type { BenchmarkRunOutcome } from '@benchsdk/runner';
import { beforeExit, task, config as upstream } from '../benchmarks/stealth/sandbox/sandbox-fs-io.bench.js';
import { MODES } from '../benchmarks/stealth/sandbox/sandbox-fs-io.js';
import { benchmarkResultsDir } from '../benchmarks/stealth/src/util/results.js';
import { substrateParticipant, withSubstrate } from './participant.js';

async function writeCombinedFsIoResults(): Promise<void> {
  const combined: unknown[] = [];
  for (const mode of MODES) {
    const modeLatest = path.join(benchmarkResultsDir(`sandbox_fs_io/${mode}`), 'latest.json');
    if (!existsSync(modeLatest)) continue;
    const parsed = JSON.parse(readFileSync(modeLatest, 'utf8')) as { results?: unknown[] };
    if (Array.isArray(parsed.results)) combined.push(...parsed.results);
  }
  const resultsDir = benchmarkResultsDir('sandbox_fs_io');
  mkdirSync(resultsDir, { recursive: true });
  const out = {
    version: '1.0',
    timestamp: new Date().toISOString(),
    suite: 'fs-io',
    mode: 'combined',
    results: combined,
  };
  writeFileSync(path.join(resultsDir, 'latest.json'), JSON.stringify(out, null, 2));
}

export const config = withSubstrate(upstream, substrateParticipant(), {
  onComplete: async (outcome: BenchmarkRunOutcome) => {
    await upstream.onComplete?.(outcome);
    await writeCombinedFsIoResults();
  },
});

export { beforeExit, task };

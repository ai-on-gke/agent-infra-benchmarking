// Upstream's Sandbox Filesystem API Throughput stealth benchmark, with
// Substrate added. Upstream writes one latest.json per sweep size
// (results/sandbox_fs_api/<size>/latest.json); this wrapper also writes a
// combined results/sandbox_fs_api/latest.json for the runner.
import { existsSync, mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import type { BenchmarkRunOutcome } from '@benchsdk/runner';
import { beforeExit, task, config as upstream } from '../benchmarks/stealth/sandbox/sandbox-fs-api.bench.js';
import { SIZE_SWEEP } from '../benchmarks/stealth/sandbox/sandbox-fs-api.js';
import { benchmarkResultsDir } from '../benchmarks/stealth/src/util/results.js';
import { substrateParticipant, withSubstrate } from './participant.js';

async function writeCombinedFsApiResults(): Promise<void> {
  const combined: unknown[] = [];
  for (const size of SIZE_SWEEP) {
    const sizeLatest = path.join(benchmarkResultsDir(`sandbox_fs_api/${size.label}`), 'latest.json');
    if (!existsSync(sizeLatest)) continue;
    const parsed = JSON.parse(readFileSync(sizeLatest, 'utf8')) as { results?: Record<string, unknown>[] };
    if (Array.isArray(parsed.results)) {
      for (const entry of parsed.results) {
        combined.push({ fileSize: size.label, ...entry });
      }
    }
  }
  const resultsDir = benchmarkResultsDir('sandbox_fs_api');
  mkdirSync(resultsDir, { recursive: true });
  const out = {
    version: '1.0',
    timestamp: new Date().toISOString(),
    suite: 'sandbox-fs-api',
    mode: 'combined',
    results: combined,
  };
  writeFileSync(path.join(resultsDir, 'latest.json'), JSON.stringify(out, null, 2));
}

export const config = withSubstrate(upstream, substrateParticipant(), {
  onComplete: async (outcome: BenchmarkRunOutcome) => {
    await upstream.onComplete?.(outcome);
    await writeCombinedFsApiResults();
  },
});

export { beforeExit, task };

// Upstream's Sandbox Rootfs stealth benchmark, with Substrate added and a
// local results JSON writer (upstream's rootfs.bench.ts has no onComplete).
import { copyFileSync, mkdirSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import type { TaskResultRecord } from '@benchsdk/client';
import type { BenchmarkRunOutcome } from '@benchsdk/runner';
import { beforeExit, task, config as upstream } from '../benchmarks/stealth/sandbox/rootfs.bench.js';
import { byTaskIndex } from '../benchmarks/stealth/src/util/records.js';
import { benchmarkResultsDir } from '../benchmarks/stealth/src/util/results.js';
import { scoreParticipantRecords } from '../benchmarks/stealth/src/util/scoring.js';
import { computeStats } from '../benchmarks/stealth/src/util/stats.js';
import { substrateParticipant, withSubstrate } from './participant.js';

const METRIC_KEYS = [
  'createMs',
  'seqWriteMBps',
  'seqReadMBps',
  'smallFileOpsPerSec',
  'destroyMs',
] as const;

async function writeRootfsResults(outcome: BenchmarkRunOutcome): Promise<void> {
  const scores = upstream.scoring ? scoreParticipantRecords(outcome.participants, upstream.scoring) : undefined;
  const results = outcome.participants.map((participant) => {
    const records = byTaskIndex(participant.records);
    const summary: Record<string, unknown> = {};
    for (const key of METRIC_KEYS) {
      const values = records
        .filter((r: TaskResultRecord) => r.status === 'success')
        .map((r: TaskResultRecord) => (r.data as Record<string, unknown> | undefined)?.[key])
        .filter((v): v is number => typeof v === 'number' && Number.isFinite(v));
      if (values.length) summary[key] = computeStats(values);
    }
    const succeeded = records.filter((r) => r.status === 'success').length;
    const successRate = records.length ? succeeded / records.length : 0;
    const compositeScore = scores?.find((s) => s.provider === participant.participant)?.compositeScore ?? 0;
    return {
      provider: participant.participant,
      iterations: records.map((r) => ({ ...r.data, status: r.status })),
      summary,
      compositeScore,
      successRate,
    };
  });

  const resultsDir = benchmarkResultsDir('sandbox_rootfs');
  mkdirSync(resultsDir, { recursive: true });
  const out = {
    version: '1.0',
    timestamp: new Date().toISOString(),
    results,
  };
  const datePath = path.join(resultsDir, `${out.timestamp.slice(0, 10)}.json`);
  writeFileSync(datePath, JSON.stringify(out, null, 2));
  copyFileSync(datePath, path.join(resultsDir, 'latest.json'));
}

export const config = withSubstrate(upstream, substrateParticipant(), {
  onComplete: async (outcome) => {
    await upstream.onComplete?.(outcome);
    await writeRootfsResults(outcome);
  },
});

export { beforeExit, task };

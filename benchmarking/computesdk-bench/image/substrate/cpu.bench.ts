// Upstream's Sandbox CPU stealth benchmark, with Substrate registered for the
// deployed ActorTemplate size tier (SUBSTRATE_CPU_SIZE, default xlarge) and a
// local results JSON writer (upstream's cpu.bench.ts has no onComplete).
import { copyFileSync, mkdirSync, writeFileSync } from 'node:fs';
import path from 'node:path';
import type { TaskResultRecord } from '@benchsdk/client';
import type { BenchmarkRunOutcome } from '@benchsdk/runner';
import { beforeExit, task, config as upstream } from '../benchmarks/stealth/sandbox/cpu.bench.js';
import { MARKET_SIZE_NAMES, PROVIDER_SIZE_OPTIONS, type MarketSize } from '../benchmarks/stealth/sandbox/sizes.js';
import { byTaskIndex } from '../benchmarks/stealth/src/util/records.js';
import { benchmarkResultsDir } from '../benchmarks/stealth/src/util/results.js';
import { scoreParticipantRecords } from '../benchmarks/stealth/src/util/scoring.js';
import { computeStats } from '../benchmarks/stealth/src/util/stats.js';
import { TEMPLATE, substrateParticipant, withSubstrate } from './participant.js';

const rawSize = (process.env.SUBSTRATE_CPU_SIZE || 'xlarge').toLowerCase() as MarketSize;
if (!MARKET_SIZE_NAMES.includes(rawSize)) {
  throw new Error(`Invalid SUBSTRATE_CPU_SIZE "${rawSize}"; expected one of ${MARKET_SIZE_NAMES.join(', ')}`);
}
const activeSize: MarketSize = rawSize;

// Register Substrate's deployed template for the active market size tier.
PROVIDER_SIZE_OPTIONS.substrate = {
  [activeSize]: { templateId: TEMPLATE },
};

const METRIC_KEYS = [
  'singleCoreMBps',
  'multiCoreMBps',
  'multiCorePerVcpuMBps',
  'scalingFactor',
  'vcpus',
  'singleMs',
  'multiMs',
  'totalMs',
] as const;

async function writeCpuResults(outcome: BenchmarkRunOutcome): Promise<void> {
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
    const scoreEntry =
      scores?.find((s) => s.provider === participant.participant && (s as { phase?: string }).phase === activeSize) ??
      scores?.find((s) => s.provider === participant.participant);
    return {
      provider: participant.participant,
      size: activeSize,
      iterations: records.map((r) => ({ ...r.data, status: r.status })),
      summary,
      compositeScore: scoreEntry?.compositeScore ?? 0,
      successRate,
    };
  });

  const resultsDir = benchmarkResultsDir('sandbox_cpu');
  mkdirSync(resultsDir, { recursive: true });
  const out = {
    version: '1.0',
    timestamp: new Date().toISOString(),
    size: activeSize,
    results,
  };
  const datePath = path.join(resultsDir, `${out.timestamp.slice(0, 10)}.json`);
  writeFileSync(datePath, JSON.stringify(out, null, 2));
  copyFileSync(datePath, path.join(resultsDir, 'latest.json'));
}

export const config = withSubstrate(upstream, substrateParticipant(), {
  phases: [{ name: activeSize, iterations: 3 }],
  onComplete: async (outcome) => {
    await upstream.onComplete?.(outcome);
    await writeCpuResults(outcome);
  },
});

export { beforeExit, task };

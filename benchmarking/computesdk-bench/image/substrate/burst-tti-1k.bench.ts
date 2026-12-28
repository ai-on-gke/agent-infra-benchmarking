// Upstream's Sandbox Burst TTI 1k stealth benchmark, with Substrate added.
import { beforeExit, task, config as upstream } from '../benchmarks/stealth/sandbox/sandbox-burst-tti-1k.bench.js';
import { substrateParticipant, withSubstrate } from './participant.js';

export const config = withSubstrate(
  upstream,
  // 1000-way burst widens create timeout to 300s (matches upstream createTimeoutMs).
  substrateParticipant({}, { timeout: 300_000 }),
);

export { beforeExit, task };

// Upstream's Sandbox Burst Survival stealth benchmark, with Substrate added.
import { beforeExit, task, config as upstream } from '../benchmarks/stealth/sandbox/sandbox-burst-survival.bench.js';
import { withSubstrate } from './participant.js';

export const config = withSubstrate(upstream);

export { beforeExit, task };

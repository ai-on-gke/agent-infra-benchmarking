// Upstream's Sandbox CI Capabilities stealth benchmark, with Substrate added.
import { beforeExit, task, config as upstream } from '../benchmarks/stealth/sandbox/sandbox-ci-capabilities.bench.js';
import { withSubstrate } from './participant.js';

export const config = withSubstrate(upstream);

export { beforeExit, task };

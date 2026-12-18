// Upstream's Sandbox OS Capabilities stealth benchmark, with Substrate added.
import { beforeExit, task, config as upstream } from '../benchmarks/stealth/sandbox/os-capabilities.bench.js';
import { withSubstrate } from './participant.js';

export const config = withSubstrate(upstream);

export { beforeExit, task };

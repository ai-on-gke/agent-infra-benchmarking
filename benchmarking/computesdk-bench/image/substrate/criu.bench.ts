// Upstream's Sandbox CRIU stealth benchmark, with Substrate added.
// Intended for microVM (Cloud Hypervisor) scenarios — gVisor kernels do not
// support CRIU checkpoint/restore.
import { beforeExit, task, config as upstream } from '../benchmarks/stealth/sandbox/sandbox-criu.bench.js';
import { withSubstrate } from './participant.js';

export const config = withSubstrate(upstream);

export { beforeExit, task };

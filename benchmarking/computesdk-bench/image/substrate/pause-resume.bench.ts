// Upstream's Sandbox Pause Resume stealth benchmark, with Substrate added.
// FileSystemService confines paths to /workspace, so snapshotWorkdir points
// populate/verify directly there.
import { beforeExit, task, config as upstream } from '../benchmarks/stealth/sandbox/sandbox-pause-resume.bench.js';
import { substrateParticipant, withSubstrate } from './participant.js';

export const config = withSubstrate(
  upstream,
  substrateParticipant({}, { snapshotWorkdir: '/workspace' }),
);

export { beforeExit, task };

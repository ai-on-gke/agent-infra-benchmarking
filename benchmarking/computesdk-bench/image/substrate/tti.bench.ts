// Upstream's burst TTI benchmark, with Substrate added to its providers.
import { defineBenchmarkConfig } from '@benchsdk/runner';
import { beforeExit, task, config as upstream } from '../benchmarks/sandbox/tti.bench.js';
import { substrateParticipant } from './participant.js';

export const config = defineBenchmarkConfig({
  ...upstream,
  participants: [substrateParticipant(), ...upstream.participants],
});

export { beforeExit, task };

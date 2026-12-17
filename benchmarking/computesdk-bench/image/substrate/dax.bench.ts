// Upstream's DAX benchmark, with Substrate added to its providers.
import { defineBenchmarkConfig } from '@benchsdk/runner';
import { beforeExit, task, config as upstream } from '../benchmarks/sandbox/dax.bench.js';
import { substrateParticipant, TEMPLATE } from './participant.js';

const participant = substrateParticipant(
  {
    env: {
      BENCH_ROOT: '/var/tmp/opencode-provider-benchmark',
      TAR_NO_CHOWN: '1',
      npm_config_tar_no_chown: 'true',
      npm_config_unsafe_perm: 'true',
    },
  },
  // The environment has to outlive the 10-minute build deadline.
  { sandboxOptions: { templateId: TEMPLATE, timeout: 900_000 } },
);

export const config = defineBenchmarkConfig({
  ...upstream,
  participants: [participant, ...upstream.participants],
});

export { beforeExit, task };

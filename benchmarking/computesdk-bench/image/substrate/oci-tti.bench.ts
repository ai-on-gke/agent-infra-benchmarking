// Upstream's OCI Boot TTI stealth benchmark, with Substrate registered as a
// template-mechanism provider backed by the ubuntu:24.04 ActorTemplate.
import { OCI_PARTICIPANTS, REFERENCE_IMAGE } from '../benchmarks/stealth/sandbox/oci-tti.js';
import { beforeExit, task, config as upstream } from '../benchmarks/stealth/sandbox/oci-tti.bench.js';
import { TEMPLATE, substrateParticipant, withSubstrate } from './participant.js';

OCI_PARTICIPANTS.substrate = {
  mechanism: 'template',
  resolve: () => ({
    sandboxOptions: { templateId: TEMPLATE },
    imageRef: REFERENCE_IMAGE,
  }),
};

export const config = withSubstrate(
  upstream,
  substrateParticipant({}, { sandboxOptions: { templateId: TEMPLATE } }),
);

export { beforeExit, task };

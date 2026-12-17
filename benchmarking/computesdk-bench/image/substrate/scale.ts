// Upstream's scale benchmark, with Substrate added to its providers.
import { providers } from '../benchmarks/scale/providers.js';
import { substrateParticipant } from './participant.js';

providers.unshift({
  // A sandbox is kept until the burst's coordinated destroy.
  ...substrateParticipant({}, { sandboxOptions: { timeout: 30 * 60_000 } }),
  // CONCURRENCY_TARGET overrides it.
  concurrencyTarget: 10,
  perRequestTimeoutMs: 120_000,
});

// The coordinator runs as it loads, so only after Substrate is a provider.
await import('../benchmarks/scale/coordinator.js');

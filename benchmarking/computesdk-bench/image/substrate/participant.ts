import type { ProviderConfig } from '../benchmarks/sandbox/types.js';
import { substrate, type SubstrateConfig } from './substrate.js';

export const TEMPLATE = process.env.SUBSTRATE_TEMPLATE || 'default-template';

/** Substrate as a participant of upstream's sandbox benchmarks. */
export function substrateParticipant(config: SubstrateConfig = {}, overrides: Partial<ProviderConfig> = {}): ProviderConfig {
  return {
    name: 'substrate',
    requiredEnvVars: [],
    createCompute: () =>
      substrate({ atespace: process.env.SUBSTRATE_ATESPACE || 'ate-env', template: TEMPLATE, ...config }),
    destroyTimeoutMs: 30_000,
    ...overrides,
  };
}

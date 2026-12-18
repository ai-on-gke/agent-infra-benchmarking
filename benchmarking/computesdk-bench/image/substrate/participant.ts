import { defineBenchmarkConfig, type BenchmarkConfig } from '@benchsdk/runner';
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

/**
 * Prepends Substrate to an upstream benchmark config while preserving
 * post-validation display fields (e.g. `display.iterations`) that upstream
 * attaches after `defineBenchmarkConfig()`.
 */
export function withSubstrate<T extends ProviderConfig>(
  upstream: BenchmarkConfig<T>,
  participant: T = substrateParticipant() as T,
  overrides: Partial<BenchmarkConfig<T>> = {},
): BenchmarkConfig<T> {
  const display = upstream.display as (NonNullable<BenchmarkConfig<T>['display']> & { iterations?: unknown }) | undefined;
  const displayIterations = display?.iterations;
  let cleanDisplay = upstream.display;
  if (display && displayIterations !== undefined) {
    const { iterations: _ignored, ...rest } = display;
    cleanDisplay = rest;
  }

  const config = defineBenchmarkConfig({
    ...upstream,
    ...(cleanDisplay ? { display: cleanDisplay } : {}),
    participants: [participant, ...upstream.participants],
    ...overrides,
  });

  if (displayIterations !== undefined && config.display) {
    (config.display as Record<string, unknown>).iterations = displayIterations;
  }
  return config;
}

import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import * as grpc from '@grpc/grpc-js';
import * as protoLoader from '@grpc/proto-loader';
import { defineProvider, type CommandResult, type RunCommandOptions, type SandboxInfo } from '@computesdk/provider';

// Environments are driven through ate-env-api (agent-substrate/env): lifecycle
// over EnvironmentService, commands over ProcessService, which it proxies to
// the guest in the actor named by the x-env-id/x-env-atespace metadata.
// Egress policies are not part of env's API: they are created through
// Substrate's own when SUBSTRATE_API_ADDR names it, by kubectl-ate otherwise.

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PROTO_ROOT = path.resolve(__dirname, './proto');

const packageDef = protoLoader.loadSync(
  ['ateenv/v1alpha/env.proto', 'ateenv/v1alpha/guest.proto', 'substrate/ateapi/v1/egress.proto'].map((p) =>
    path.join(PROTO_ROOT, p),
  ),
  {
    keepCase: true,
    longs: String,
    enums: String,
    defaults: true,
    oneofs: true,
    includeDirs: [PROTO_ROOT],
  },
);

const loaded = grpc.loadPackageDefinition(packageDef) as any;
const ateenv = loaded.ateenv.v1alpha;
const ateapi = loaded.substrate.ateapi.v1;

const DEFAULT_API_ADDR = 'ate-env-api.ate-env.svc.cluster.local:7777';
const DEFAULT_ATESPACE = 'ate-env';
const READY_POLL_MS = 20;
const WAKE_PROBE_ID = 'substrate-provider-wake';
const API_EGRESS_TIMEOUT_MS = 5_000;
const DEFAULT_API_TOKEN_FILE = '/var/run/secrets/ateapi/token';
const DEFAULT_API_CA_FILE = '/var/run/secrets/servicedns-ca/trust-bundle.pem';

export interface SubstrateConfig {
  atespace?: string;
  template?: string;
  apiAddr?: string;
  kubectlAtePath?: string;
  // Set for every command, on top of the guest's environment.
  env?: Record<string, string>;
}

export interface SubstrateSandbox {
  id: string;
  atespace: string;
  apiAddr: string;
  template: string;
  env?: Record<string, string>;
  createdAt: Date;
  // Where create's time went, logged with the first command's and then dropped.
  timings?: { createMs: number; egressMs: number; egressVia: string; wakeMs: number };
}

interface Clients {
  envs: any;
  procs: any;
}

// Created once per address and shared by every sandbox.
const clientsByAddr = new Map<string, Clients>();

function clients(addr: string): Clients {
  let c = clientsByAddr.get(addr);
  if (!c) {
    const creds = grpc.credentials.createInsecure();
    c = { envs: new ateenv.EnvironmentService(addr, creds), procs: new ateenv.ProcessService(addr, creds) };
    clientsByAddr.set(addr, c);
  }
  return c;
}

function apiAddrOf(config: SubstrateConfig): string {
  return config.apiAddr || process.env.SUBSTRATE_ENV_API_ADDR || DEFAULT_API_ADDR;
}

function atespaceOf(config: SubstrateConfig): string {
  return config.atespace || process.env.SUBSTRATE_ATESPACE || DEFAULT_ATESPACE;
}

function unary<T>(client: any, method: string, request: object, timeoutMs = 60_000, metadata = new grpc.Metadata()): Promise<T> {
  return new Promise((resolve, reject) => {
    client[method](request, metadata, { deadline: new Date(Date.now() + timeoutMs) }, (err: any, res: T) =>
      err ? reject(err) : resolve(res),
    );
  });
}

function envMetadata(sandbox: SubstrateSandbox): grpc.Metadata {
  const md = new grpc.Metadata();
  md.set('x-env-id', sandbox.id);
  md.set('x-env-atespace', sandbox.atespace);
  return md;
}

function exec(procs: any, sandbox: SubstrateSandbox, command: string, options?: RunCommandOptions): Promise<CommandResult> {
  const start = performance.now();
  const deadline = new Date(Date.now() + (options?.timeout ?? 60_000));
  const md = envMetadata(sandbox);

  return new Promise((resolve, reject) => {
    procs.StartProcess({ command: ['sh', '-c', command], env: sandbox.env ?? {} }, md, { deadline }, (err: any, proc: any) => {
      if (err) return reject(err);

      const stream = procs.StreamProcessOutput({ process_id: proc.process_id, follow: true }, md, { deadline });
      let stdout = '';
      let stderr = '';
      let exitCode = 0;

      stream.on('data', (chunk: any) => {
        if (chunk.stdout) {
          const s = Buffer.from(chunk.stdout).toString('utf8');
          stdout += s;
          options?.onStdout?.(s);
        }
        if (chunk.stderr) {
          const s = Buffer.from(chunk.stderr).toString('utf8');
          stderr += s;
          options?.onStderr?.(s);
        }
        if (chunk.exit) {
          exitCode = chunk.exit.exit_code ?? 0;
        }
      });
      stream.on('error', (streamErr: any) => {
        console.error('Partial stdout tail:', stdout.slice(-1000));
        console.error('Partial stderr tail:', stderr.slice(-1000));
        reject(streamErr);
      });
      stream.on('end', () => {
        resolve({ stdout, stderr, exitCode, durationMs: Math.round(performance.now() - start) });
      });
    });
  });
}

// CreateEnvironment only records the actor: the first request routed to it is
// what starts it, and ate-env-api holds that request until the guest answers.
// So one GetProcess for a process that does not exist both wakes the actor and
// returns, as NOT_FOUND, once it serves.
async function waitAwake(procs: any, sandbox: SubstrateSandbox, timeoutMs: number): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  let last = 'no attempt made';
  while (Date.now() < deadline) {
    try {
      await unary(procs, 'GetProcess', { process_id: WAKE_PROBE_ID }, deadline - Date.now(), envMetadata(sandbox));
      return;
    } catch (e: any) {
      if (e.code === grpc.status.NOT_FOUND) return;
      // The actor crashed, which no retry gets past.
      if (e.code === grpc.status.FAILED_PRECONDITION) throw e;
      last = e.details || e.message || String(e);
    }
    await new Promise((r) => setTimeout(r, READY_POLL_MS));
  }
  throw new Error(`Timed out after ${timeoutMs}ms waiting for environment ${sandbox.atespace}/${sandbox.id} (last error: ${last})`);
}

const EGRESS_POLICY = `rules:
- tlsPassthrough:
    hostnames:
    - "*"
    ports:
      numbers:
      - 443
- http:
    hostnames:
    - "*"
    ports:
      numbers:
      - 80
`;

const EGRESS_RULES = [
  { tls_passthrough: { hostnames: ['*'], ports: { numbers: [443] } } },
  { http: { hostnames: ['*'], ports: { numbers: [80] } } },
];

// Substrate's API, for every sandbox's egress policy over one connection:
// kubectl-ate is a process and an API-server port-forward for each. Only used
// when SUBSTRATE_API_ADDR is set; never falls back to spawning kubectl-ate on
// transient/timeout failures, which would fork-bomb under high concurrency.
let control: any;
let controlWarned = false;
const TOKEN_CACHE_MS = 30_000;
let cachedToken: { value: string; expiresAt: number } | undefined;

function controlClient(): any {
  const addr = process.env.SUBSTRATE_API_ADDR;
  if (!addr) return undefined;
  if (!control) {
    const ca = fs.readFileSync(process.env.SUBSTRATE_API_CA_FILE || DEFAULT_API_CA_FILE);
    const tokenFile = process.env.SUBSTRATE_API_TOKEN_FILE || DEFAULT_API_TOKEN_FILE;
    // Cache briefly so high-concurrency bursts don't open thousands of FDs,
    // while still picking up kubelet token rotations.
    const token = grpc.credentials.createFromMetadataGenerator((_params, callback) => {
      const now = Date.now();
      if (cachedToken && now < cachedToken.expiresAt) {
        const md = new grpc.Metadata();
        md.set('authorization', `Bearer ${cachedToken.value}`);
        return callback(null, md);
      }
      fs.readFile(tokenFile, 'utf8', (err, data) => {
        if (err) return callback(err);
        const value = data.trim();
        cachedToken = { value, expiresAt: Date.now() + TOKEN_CACHE_MS };
        const md = new grpc.Metadata();
        md.set('authorization', `Bearer ${value}`);
        callback(null, md);
      });
    });
    control = new ateapi.Control(addr, grpc.credentials.combineChannelCredentials(grpc.credentials.createSsl(ca), token));
  }
  return control;
}

function kubectlAteEgressPolicy(kubectlAte: string, sandbox: SubstrateSandbox): Promise<void> {
  return new Promise((resolve) => {
    const cp = spawn(kubectlAte, ['create', 'egress-policy', sandbox.id, '-a', sandbox.atespace, '-f', '-'], {
      stdio: ['pipe', 'ignore', 'ignore'],
    });
    cp.on('error', () => resolve());
    cp.on('close', () => resolve());
    cp.stdin.on('error', () => {});
    cp.stdin.end(EGRESS_POLICY);
  });
}

// Best effort, as before: a sandbox without one still runs commands. Returns
// what created it, or why nothing did.
async function createEgressPolicy(kubectlAte: string, sandbox: SubstrateSandbox): Promise<string> {
  if (process.env.SUBSTRATE_SKIP_EGRESS_POLICY === '1') {
    return 'skipped';
  }
  const client = controlClient();
  if (client) {
    try {
      await unary(
        client,
        'CreateActorEgressPolicy',
        {
          actor: { atespace: sandbox.atespace, name: sandbox.id },
          egress_policy: { metadata: { atespace: sandbox.atespace, name: 'default' }, rules: EGRESS_RULES },
        },
        API_EGRESS_TIMEOUT_MS,
      );
      return 'api';
    } catch (e: any) {
      if (!controlWarned) {
        console.error(
          `substrate: creating egress policies through ${process.env.SUBSTRATE_API_ADDR} failed (skipping best-effort, not spawning kubectl-ate): ${e.details || e.message || e}`,
        );
        controlWarned = true;
      }
      return 'api-failed';
    }
  }
  await kubectlAteEgressPolicy(kubectlAte, sandbox);
  return 'kubectl-ate';
}

function toInfoStatus(status: string): SandboxInfo['status'] {
  switch (status) {
    case 'ENVIRONMENT_STATUS_RESUMING':
    case 'ENVIRONMENT_STATUS_RUNNING':
      return 'running';
    case 'ENVIRONMENT_STATUS_CRASHED':
      return 'error';
    default:
      return 'stopped';
  }
}

const activeSandboxes = new Map<string, SubstrateSandbox>();

const provider = defineProvider<SubstrateSandbox, SubstrateConfig>({
  name: 'substrate',
  methods: {
    sandbox: {
      create: async (config, options) => {
        const apiAddr = apiAddrOf(config);
        const { envs, procs } = clients(apiAddr);
        const atespace = atespaceOf(config);
        const template = process.env.SUBSTRATE_TEMPLATE || (options as any)?.templateId || config.template || 'default-template';
        const kubectlAte = config.kubectlAtePath || process.env.KUBECTL_ATE_PATH || 'kubectl-ate';
        const sandbox: SubstrateSandbox = {
          id: 'sbx-' + Math.random().toString(36).slice(2, 10),
          atespace,
          apiAddr,
          template,
          env: config.env,
          createdAt: new Date(),
        };

        const start = performance.now();
        await unary(envs, 'CreateEnvironment', { id: sandbox.id, atespace, template: { name: template, atespace } });
        const created = performance.now();
        const timings = { createMs: created - start, egressMs: 0, egressVia: '', wakeMs: 0 };

        // The policy needs only the actor's record, so the actor wakes while
        // it is created. Both are done before a command can use the network.
        const readyTimeout = Number(process.env.SUBSTRATE_READY_TIMEOUT_MS) || options?.timeout || 60_000;
        try {
          await Promise.all([
            createEgressPolicy(kubectlAte, sandbox).then((via) => {
              timings.egressVia = via;
              timings.egressMs = performance.now() - created;
            }),
            waitAwake(procs, sandbox, readyTimeout).then(() => {
              timings.wakeMs = performance.now() - created;
            }),
          ]);
        } catch (err) {
          await unary(envs, 'DeleteEnvironment', { id: sandbox.id, atespace }).catch(() => {});
          throw err;
        }
        sandbox.timings = timings;

        activeSandboxes.set(sandbox.id, sandbox);
        return { sandbox, sandboxId: sandbox.id };
      },

      getById: async (config, sandboxId) => {
        const atespace = activeSandboxes.get(sandboxId)?.atespace || atespaceOf(config);
        const apiAddr = apiAddrOf(config);
        try {
          const res: any = await unary(clients(apiAddr).envs, 'GetEnvironment', { id: sandboxId, atespace });
          const env = res.environment;
          const sandbox = activeSandboxes.get(sandboxId) ?? {
            id: env.id,
            atespace: env.atespace,
            apiAddr,
            template: env.template?.name ?? '',
            createdAt: new Date(),
          };
          return { sandbox, sandboxId };
        } catch (err: any) {
          if (err.code === grpc.status.NOT_FOUND) return null;
          throw err;
        }
      },

      // env's API has no ListEnvironments yet, so only this process's sandboxes are listed.
      list: async () => {
        return Array.from(activeSandboxes.values()).map((s) => ({ sandbox: s, sandboxId: s.id }));
      },

      destroy: async (config, sandboxId) => {
        const atespace = activeSandboxes.get(sandboxId)?.atespace || atespaceOf(config);
        activeSandboxes.delete(sandboxId);
        await unary(clients(apiAddrOf(config)).envs, 'DeleteEnvironment', { id: sandboxId, atespace }).catch(() => {});
      },

      runCommand: async (sandbox: SubstrateSandbox, command: string, options?: RunCommandOptions): Promise<CommandResult> => {
        const result = await exec(clients(sandbox.apiAddr).procs, sandbox, command, options);
        const t = sandbox.timings;
        if (t) {
          sandbox.timings = undefined;
          console.error(
            `substrate: ${sandbox.id} create=${t.createMs.toFixed(0)}ms egress=${t.egressMs.toFixed(0)}ms(${t.egressVia}) ` +
              `wake=${t.wakeMs.toFixed(0)}ms first-command=${result.durationMs}ms`,
          );
        }
        return result;
      },

      getInfo: async (sandbox): Promise<SandboxInfo> => {
        const res: any = await unary(clients(sandbox.apiAddr).envs, 'GetEnvironment', { id: sandbox.id, atespace: sandbox.atespace });
        return {
          id: sandbox.id,
          provider: 'substrate',
          status: toInfoStatus(res.environment?.status),
          createdAt: sandbox.createdAt,
          // Environments have no execution timeout; they live until deleted.
          timeout: 0,
          metadata: { atespace: sandbox.atespace, template: sandbox.template },
        };
      },

      getUrl: async () => {
        throw new Error('substrate: ate-env-api does not route HTTP to an environment, so it has no URL');
      },
    },
  },
});

export const substrate = provider;
export default substrate;

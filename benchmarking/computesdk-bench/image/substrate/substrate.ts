import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import * as grpc from '@grpc/grpc-js';
import * as protoLoader from '@grpc/proto-loader';
import {
  defineProvider,
  type CommandResult,
  type FileEntry,
  type RunCommandOptions,
  type SandboxInfo,
} from '@computesdk/provider';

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
const PAUSE_TIMEOUT_MS = 120_000;
const FS_TIMEOUT_MS = 300_000;
const WRITE_CHUNK_BYTES = 256 * 1024;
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
  fs: any;
}

// Created once per address and shared by every sandbox.
const clientsByAddr = new Map<string, Clients>();

function clients(addr: string): Clients {
  let c = clientsByAddr.get(addr);
  if (!c) {
    const creds = grpc.credentials.createInsecure();
    c = {
      envs: new ateenv.EnvironmentService(addr, creds),
      procs: new ateenv.ProcessService(addr, creds),
      fs: new ateenv.FileSystemService(addr, creds),
    };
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

function shellQuote(value: string): string {
  return `'${value.replace(/'/g, `'\\''`)}'`;
}

function readFileGrpc(fsClient: any, sandbox: SubstrateSandbox, filePath: string): Promise<string> {
  const deadline = new Date(Date.now() + FS_TIMEOUT_MS);
  const md = envMetadata(sandbox);

  return new Promise((resolve, reject) => {
    const stream = fsClient.ReadFile({ path: filePath }, md, { deadline });
    const chunks: Buffer[] = [];
    stream.on('data', (msg: any) => {
      if (msg.chunk) {
        chunks.push(Buffer.isBuffer(msg.chunk) ? msg.chunk : Buffer.from(msg.chunk));
      }
    });
    stream.on('error', (err: any) => reject(err));
    stream.on('end', () => resolve(Buffer.concat(chunks).toString('utf8')));
  });
}

function writeFileGrpc(fsClient: any, sandbox: SubstrateSandbox, filePath: string, content: string): Promise<void> {
  const deadline = new Date(Date.now() + FS_TIMEOUT_MS);
  const md = envMetadata(sandbox);
  const data = Buffer.from(content, 'utf8');

  return new Promise((resolve, reject) => {
    let settled = false;
    const done = (err?: any) => {
      if (settled) return;
      settled = true;
      if (err) reject(err);
      else resolve();
    };

    const stream = fsClient.WriteFile(md, { deadline }, (err: any) => done(err));
    stream.on('error', (err: any) => done(err));

    // Guest rejects zero-message streams, so always send at least one message.
    if (data.length === 0) {
      stream.write({ path: filePath, chunk: Buffer.alloc(0) });
      stream.end();
      return;
    }

    let offset = 0;
    const pump = () => {
      while (!settled && offset < data.length) {
        const end = Math.min(offset + WRITE_CHUNK_BYTES, data.length);
        const chunk = data.subarray(offset, end);
        const msg = offset === 0 ? { path: filePath, chunk } : { chunk };
        offset = end;
        if (!stream.write(msg)) {
          stream.once('drain', pump);
          return;
        }
      }
      if (!settled) stream.end();
    };
    pump();
  });
}

async function waitSuspended(envs: any, sandbox: SubstrateSandbox, timeoutMs: number): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  let lastStatus = 'ENVIRONMENT_STATUS_UNSPECIFIED';
  while (Date.now() < deadline) {
    const res: any = await unary(
      envs,
      'GetEnvironment',
      { id: sandbox.id, atespace: sandbox.atespace },
      Math.max(1_000, deadline - Date.now()),
    );
    lastStatus = res.environment?.status ?? lastStatus;
    if (lastStatus === 'ENVIRONMENT_STATUS_SUSPENDED' || lastStatus === 'ENVIRONMENT_STATUS_PAUSED') {
      return;
    }
    if (lastStatus === 'ENVIRONMENT_STATUS_CRASHED' || lastStatus === 'ENVIRONMENT_STATUS_DELETING') {
      throw new Error(`Environment ${sandbox.atespace}/${sandbox.id} entered ${lastStatus} while suspending`);
    }
    await new Promise((r) => setTimeout(r, READY_POLL_MS));
  }
  throw new Error(
    `Timed out after ${timeoutMs}ms waiting for ${sandbox.atespace}/${sandbox.id} to suspend (last status: ${lastStatus})`,
  );
}

function exec(procs: any, sandbox: SubstrateSandbox, command: string, options?: RunCommandOptions): Promise<CommandResult> {
  const start = performance.now();
  const timeoutMs = options?.timeout ?? 60_000;
  const deadline = new Date(Date.now() + timeoutMs);
  const md = envMetadata(sandbox);
  const env = options?.env ? { ...(sandbox.env ?? {}), ...options.env } : (sandbox.env ?? {});
  const timeout = options?.timeout
    ? { seconds: Math.floor(timeoutMs / 1000), nanos: (timeoutMs % 1000) * 1_000_000 }
    : undefined;

  return new Promise((resolve, reject) => {
    procs.StartProcess({ command: ['sh', '-c', command], env, ...(timeout ? { timeout } : {}) }, md, { deadline }, (err: any, proc: any) => {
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

      pause: async (sandbox: SubstrateSandbox): Promise<void> => {
        const { envs } = clients(sandbox.apiAddr);
        const timeoutMs = Number(process.env.SUBSTRATE_PAUSE_TIMEOUT_MS) || PAUSE_TIMEOUT_MS;
        await unary(envs, 'SuspendEnvironment', { id: sandbox.id, atespace: sandbox.atespace }, timeoutMs);
        await waitSuspended(envs, sandbox, timeoutMs);
      },

      resume: async (sandbox: SubstrateSandbox): Promise<SubstrateSandbox> => {
        const { procs } = clients(sandbox.apiAddr);
        const readyTimeout = Number(process.env.SUBSTRATE_READY_TIMEOUT_MS) || 60_000;
        await waitAwake(procs, sandbox, readyTimeout);
        return sandbox;
      },

      filesystem: {
        readFile: async (sandbox: SubstrateSandbox, filePath: string): Promise<string> => {
          return readFileGrpc(clients(sandbox.apiAddr).fs, sandbox, filePath);
        },

        writeFile: async (sandbox: SubstrateSandbox, filePath: string, content: string): Promise<void> => {
          await writeFileGrpc(clients(sandbox.apiAddr).fs, sandbox, filePath, content);
        },

        mkdir: async (sandbox: SubstrateSandbox, dirPath: string, runCommand): Promise<void> => {
          const res = await runCommand(sandbox, `mkdir -p -- ${shellQuote(dirPath)}`);
          if (res.exitCode !== 0) {
            throw new Error(`mkdir ${dirPath} failed (exit ${res.exitCode}): ${res.stderr || res.stdout}`);
          }
        },

        readdir: async (sandbox: SubstrateSandbox, dirPath: string, runCommand): Promise<FileEntry[]> => {
          const script =
            `const fs = require('node:fs'), p = require('node:path');` +
            `const dir = process.argv[1];` +
            `const out = fs.readdirSync(dir, { withFileTypes: true }).map((d) => {` +
            `  const st = fs.lstatSync(p.join(dir, d.name));` +
            `  return { name: d.name, type: d.isDirectory() ? 'directory' : 'file', size: st.size, mtimeMs: st.mtimeMs };` +
            `});` +
            `process.stdout.write(JSON.stringify(out));`;
          const res = await runCommand(sandbox, `node -e ${shellQuote(script)} -- ${shellQuote(dirPath)}`);
          if (res.exitCode !== 0) {
            throw new Error(`readdir ${dirPath} failed (exit ${res.exitCode}): ${res.stderr || res.stdout}`);
          }
          const entries = JSON.parse(res.stdout || '[]') as Array<{
            name: string;
            type: 'file' | 'directory';
            size: number;
            mtimeMs: number;
          }>;
          return entries.map((e) => ({
            name: e.name,
            type: e.type,
            size: e.size,
            modified: new Date(e.mtimeMs),
          }));
        },

        exists: async (sandbox: SubstrateSandbox, targetPath: string, runCommand): Promise<boolean> => {
          const res = await runCommand(sandbox, `test -e ${shellQuote(targetPath)}`);
          return res.exitCode === 0;
        },

        remove: async (sandbox: SubstrateSandbox, targetPath: string, runCommand): Promise<void> => {
          const res = await runCommand(sandbox, `rm -rf -- ${shellQuote(targetPath)}`);
          if (res.exitCode !== 0) {
            throw new Error(`remove ${targetPath} failed (exit ${res.exitCode}): ${res.stderr || res.stdout}`);
          }
        },
      },
    },
  },
});

export const substrate = provider;
export default substrate;

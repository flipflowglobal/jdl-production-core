// RPC endpoint builder + FailoverProvider tests.
// Hermetic: local HTTP JSON-RPC servers are real servers on 127.0.0.1; no
// public network access and no mocked provider internals.
// Run: npm test (node --test)
import { test } from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { ethers } from 'ethers';
import {
  PUBLIC_ARB_RPCS,
  PUBLIC_ARB_SEPOLIA_RPCS,
  PUBLIC_ARB_RPC,
  buildRpcEndpoints,
  envChainId,
  isValidRpc,
  redactRpc,
} from '../src/rpc.js';
import { makeProvider, chainHealth, contractState, NEXUS_ABI } from '../src/chain.js';

const ABI = new ethers.AbiCoder();
const iface = new ethers.Interface(NEXUS_ABI);
const SELECTORS = new Map([
  ['owner', iface.getFunction('owner').selector],
  ['paused', iface.getFunction('paused').selector],
  ['AAVE_POOL', iface.getFunction('AAVE_POOL').selector],
  ['UNISWAP_V3_ROUTER', iface.getFunction('UNISWAP_V3_ROUTER').selector],
  ['BALANCER_VAULT', iface.getFunction('BALANCER_VAULT').selector],
]);
const SELECTOR_NAMES = new Map([...SELECTORS].map(([name, selector]) => [selector, name]));

const OWNER = '0x' + '11'.repeat(20);
const AAVE = '0x' + '22'.repeat(20);
const ROUTER = '0x' + '33'.repeat(20);
const VAULT = '0x' + '44'.repeat(20);
const BYTECODE = '0x60016000d55c394ca0558c3f';

function rpcReply(payload, state) {
  if (state.failMethods && state.failMethods.has(payload.method)) {
    return { jsonrpc: '2.0', id: payload.id, error: { code: -32005, message: 'rate limited' } };
  }
  switch (payload.method) {
    case 'eth_chainId':
      return { jsonrpc: '2.0', id: payload.id, result: '0x' + state.chainId.toString(16) };
    case 'eth_blockNumber':
      return { jsonrpc: '2.0', id: payload.id, result: '0x' + state.blockNumber.toString(16) };
    case 'eth_getCode':
      return { jsonrpc: '2.0', id: payload.id, result: BYTECODE };
    case 'eth_call': {
      const data = payload.params?.[0]?.data || '';
      const name = SELECTOR_NAMES.get(data.slice(0, 10));
      if (name === 'owner') {
        return { jsonrpc: '2.0', id: payload.id, result: ABI.encode(['address'], [OWNER]) };
      }
      if (name === 'paused') {
        return { jsonrpc: '2.0', id: payload.id, result: ABI.encode(['bool'], [false]) };
      }
      if (name === 'AAVE_POOL') {
        return { jsonrpc: '2.0', id: payload.id, result: ABI.encode(['address'], [AAVE]) };
      }
      if (name === 'UNISWAP_V3_ROUTER') {
        return { jsonrpc: '2.0', id: payload.id, result: ABI.encode(['address'], [ROUTER]) };
      }
      if (name === 'BALANCER_VAULT') {
        return { jsonrpc: '2.0', id: payload.id, result: ABI.encode(['address'], [VAULT]) };
      }
      return { jsonrpc: '2.0', id: payload.id, error: { code: -32601, message: 'unknown selector' } };
    }
    default:
      return { jsonrpc: '2.0', id: payload.id, error: { code: -32601, message: 'method not supported' } };
  }
}

async function startRpcServer(initial = {}) {
  const state = {
    mode: 'ok',
    chainId: 42161,
    blockNumber: 123,
    delayMs: 0,
    failMethods: null,
    ...initial,
  };
  const requests = [];
  const timers = new Set();

  const send = (res, payloads, wasBatch) => {
    if (res.destroyed) return;
    if (state.mode === 'http429' || state.mode === 'http503') {
      const status = state.mode === 'http429' ? 429 : 503;
      res.writeHead(status, { 'content-type': 'text/plain' });
      res.end(state.mode === 'http429' ? 'Monthly capacity limit exceeded' : 'service unavailable');
      return;
    }
    const replies = payloads.map((p) => {
      if (state.mode === 'jsonrpc-error') {
        return { jsonrpc: '2.0', id: p.id, error: { code: -32005, message: 'rate limited' } };
      }
      return rpcReply(p, state);
    });
    res.writeHead(200, { 'content-type': 'application/json' });
    res.end(JSON.stringify(wasBatch ? replies : replies[0]));
  };

  const server = http.createServer((req, res) => {
    let raw = '';
    req.on('data', (chunk) => { raw += chunk; });
    req.on('end', () => {
      let parsed;
      try {
        parsed = JSON.parse(raw || '{}');
      } catch {
        res.writeHead(400, { 'content-type': 'text/plain' });
        res.end('bad json');
        return;
      }
      const wasBatch = Array.isArray(parsed);
      const payloads = wasBatch ? parsed : [parsed];
      for (const payload of payloads) requests.push(payload);
      if (state.delayMs > 0) {
        const timer = setTimeout(() => {
          timers.delete(timer);
          send(res, payloads, wasBatch);
        }, state.delayMs);
        timers.add(timer);
        return;
      }
      send(res, payloads, wasBatch);
    });
  });

  await new Promise((resolve, reject) => {
    server.once('error', reject);
    server.listen(0, '127.0.0.1', resolve);
  });
  const { port } = server.address();
  return {
    url: `http://127.0.0.1:${port}`,
    state,
    requests,
    methods: () => requests.map((r) => r.method),
    async close() {
      for (const timer of timers) clearTimeout(timer);
      timers.clear();
      server.closeAllConnections?.();
      await new Promise((resolve) => server.close(resolve));
    },
  };
}

test('rpc endpoint builder mirrors the Python multi-public contract', () => {
  for (const pool of [PUBLIC_ARB_RPCS, PUBLIC_ARB_SEPOLIA_RPCS]) {
    assert.ok(pool.length >= 2);
    assert.equal(new Set(pool).size, pool.length);
    assert.ok(pool.every((u) => u.startsWith('https://') && isValidRpc(u)));
  }
  assert.equal(PUBLIC_ARB_RPC, PUBLIC_ARB_RPCS[0]);
  assert.deepEqual(buildRpcEndpoints({}), [...PUBLIC_ARB_RPCS]);
  assert.deepEqual(buildRpcEndpoints({ CHAIN_ID: '421614' }), [...PUBLIC_ARB_SEPOLIA_RPCS]);
  assert.equal(envChainId({ CHAIN_ID: 'bogus' }), 42161);
  assert.equal(envChainId({ CHAIN_ID: '421614' }), 421614);

  const alch = (key) => `https://arb-mainnet.g.alchemy.com/v2/${key}`;
  const ordered = buildRpcEndpoints({
    ALCHEMY_ARB_KEY: 'primary',
    ALCHEMY_KEY_10: 'ten',
    ALCHEMY_KEY_2: 'two',
    ALCHEMY_KEY_BACKUP: 'backup',
    RPC_URL: 'https://primary.rpc/one',
    ARB_RPC_URL: 'https://ignored-alias.rpc/x',
    RPC_URL10: 'https://numbered.rpc/ten',
    RPC_URL2: 'https://numbered.rpc/two',
    RPC_URL_BACKUP: 'https://numbered.rpc/backup',
    RPC_URL_SEPOLIA: 'https://ignored-sep.rpc/x',
    RPC_FALLBACKS: 'https://fb.rpc/a,https://fb.rpc/b',
  });
  assert.deepEqual(ordered, [
    alch('primary'), alch('two'), alch('ten'), alch('backup'),
    'https://primary.rpc/one',
    'https://numbered.rpc/two', 'https://numbered.rpc/ten', 'https://numbered.rpc/backup',
    'https://fb.rpc/a', 'https://fb.rpc/b',
    ...PUBLIC_ARB_RPCS,
  ]);

  const sepolia = buildRpcEndpoints({
    CHAIN_ID: '421614',
    RPC_URL_SEPOLIA: 'https://my-sep.rpc/one',
    ALCHEMY_ARB_KEY: 'mainnet-only',
    ALCHEMY_KEY_2: 'mainnet-only-two',
    RPC_URL2: 'https://my-sep.rpc/two',
  });
  assert.deepEqual(sepolia, [
    'https://my-sep.rpc/one', 'https://my-sep.rpc/two', ...PUBLIC_ARB_SEPOLIA_RPCS,
  ]);
  assert.ok(sepolia.every((u) => !u.includes('alchemy.com')));

  const mainWithSep = buildRpcEndpoints({
    RPC_URL_SEPOLIA: 'https://my-sep.rpc/one',
    RPC_URL: 'https://my-main.rpc/one',
  });
  assert.deepEqual(mainWithSep, ['https://my-main.rpc/one', ...PUBLIC_ARB_RPCS]);

  const filtered = buildRpcEndpoints({
    ALCHEMY_ARB_KEY: 'YOUR_ALCHEMY_KEY_HERE',
    ALCHEMY_KEY_2: 'your_alchemy_key_here',
    RPC_URL: 'https://arb-mainnet.g.alchemy.com/v2/YOUR_ALCHEMY_KEY_HERE',
    ARB_RPC_URL: 'https://real.alias.rpc/x',
    RPC_URL2: '   ',
    RPC_URL3: 'https://valid.rpc/three',
    RPC_FALLBACKS: ' , https://fb.rpc/ok , https://your_key.invalid/x ',
  });
  assert.deepEqual(filtered, ['https://valid.rpc/three', 'https://fb.rpc/ok', ...PUBLIC_ARB_RPCS]);
  assert.equal(isValidRpc('   '), false);
  assert.equal(isValidRpc('https://x.rpc/a b'), false);
  assert.equal(isValidRpc('https://x.rpc/YOUR_KEY'), false);

  const deduped = buildRpcEndpoints({
    RPC_URL: 'https://dup.rpc/x',
    RPC_URL2: 'https://dup.rpc/x',
    RPC_URL3: 'https://second.rpc/y',
    RPC_URL4: PUBLIC_ARB_RPCS[2],
    RPC_FALLBACKS: `https://second.rpc/y,https://fb.rpc/z,${PUBLIC_ARB_RPCS[0]}`,
  });
  assert.deepEqual(deduped, [
    'https://dup.rpc/x', 'https://second.rpc/y', 'https://fb.rpc/z', ...PUBLIC_ARB_RPCS,
  ]);
  assert.equal(new Set(deduped).size, deduped.length);
});

test('redactRpc strips credentials, paths and query strings', () => {
  assert.equal(
    redactRpc('https://arb-mainnet.g.alchemy.com/v2/SUPERSECRET?token=abc'),
    'https://arb-mainnet.g.alchemy.com',
  );
  assert.equal(
    redactRpc('https://user:pass@rpc.example.com:8545/path?key=1'),
    'https://rpc.example.com:8545',
  );
  assert.equal(redactRpc('not a url'), '(invalid rpc url)');
  assert.equal(redactRpc(''), '(none)');
  assert.equal(redactRpc(undefined), '(none)');
  assert.ok(!redactRpc('https://host.example/v2/SECRET').includes('SECRET'));
});

test('fails over an HTTP 429 endpoint to a healthy one and stays on it', async () => {
  const first = await startRpcServer({ mode: 'http429' });
  const second = await startRpcServer({ chainId: 42161, blockNumber: 99 });
  const provider = makeProvider([first.url, second.url], { chainId: 42161, timeoutMs: 500 });
  try {
    const health = await chainHealth(provider, 42161);
    assert.deepEqual(health, { chainId: 42161, block: 99, isArbitrum: true });
    assert.equal(provider.activeEndpoint, second.url);
    assert.ok(second.methods().includes('eth_chainId'));
    assert.ok(second.methods().includes('eth_blockNumber'));
    assert.ok(!first.methods().includes('eth_blockNumber'));
  } finally {
    provider.destroy();
    await first.close();
    await second.close();
  }
});

test('fails over a hanging endpoint using the per-endpoint timeout', async () => {
  const slow = await startRpcServer({ chainId: 42161, blockNumber: 1, delayMs: 600 });
  const good = await startRpcServer({ chainId: 42161, blockNumber: 42 });
  const provider = makeProvider([slow.url, good.url], { chainId: 42161, timeoutMs: 150 });
  try {
    const started = Date.now();
    assert.equal(await provider.getBlockNumber(), 42);
    assert.ok(Date.now() - started < 550, 'timed-out endpoint must not block the request');
    assert.equal(provider.activeEndpoint, good.url);
  } finally {
    provider.destroy();
    await slow.close();
    await good.close();
  }
});

test('skips an endpoint reporting the wrong chain', async () => {
  const wrong = await startRpcServer({ chainId: 421614, blockNumber: 7 });
  const right = await startRpcServer({ chainId: 42161, blockNumber: 55 });
  const provider = makeProvider([wrong.url, right.url], { chainId: 42161, timeoutMs: 500 });
  try {
    assert.equal(await provider.getBlockNumber(), 55);
    assert.equal(provider.activeEndpoint, right.url);
    assert.deepEqual([...new Set(wrong.methods())], ['eth_chainId']);
    assert.ok(right.methods().includes('eth_blockNumber'));
    assert.equal((await provider.getNetwork()).chainId, 42161n);
  } finally {
    provider.destroy();
    await wrong.close();
    await right.close();
  }
});

test('fails over a JSON-RPC method error and rotates after active endpoint fails', async () => {
  const first = await startRpcServer({
    chainId: 42161,
    blockNumber: 10,
    failMethods: new Set(['eth_blockNumber']),
  });
  const second = await startRpcServer({ chainId: 42161, blockNumber: 20 });
  const provider = makeProvider([first.url, second.url], { chainId: 42161, timeoutMs: 500 });
  try {
    assert.equal(await provider.getBlockNumber(), 20);
    assert.equal(provider.activeEndpoint, second.url);
    assert.ok(first.methods().includes('eth_blockNumber'));
    assert.ok(second.methods().includes('eth_blockNumber'));
    assert.equal(provider.endpointCount, 2);
  } finally {
    provider.destroy();
    await first.close();
    await second.close();
  }

  const primary = await startRpcServer({ chainId: 42161, blockNumber: 100 });
  const backup = await startRpcServer({ chainId: 42161, blockNumber: 200 });
  const rotating = makeProvider([primary.url, backup.url], { chainId: 42161, timeoutMs: 500 });
  try {
    assert.equal(await rotating.getBlockNumber(), 100);
    assert.equal(rotating.activeEndpoint, primary.url);
    primary.state.mode = 'http503';
    assert.equal(await rotating.getBlockNumber(), 200);
    assert.equal(rotating.activeEndpoint, backup.url);
    const primaryCallsAfterFailover = primary.methods().filter((m) => m === 'eth_blockNumber').length;
    const backupCallsAfterFailover = backup.methods().filter((m) => m === 'eth_blockNumber').length;
    assert.equal(await rotating.getBlockNumber(), 200);
    assert.equal(primary.methods().filter((m) => m === 'eth_blockNumber').length,
      primaryCallsAfterFailover, 'failed primary is not retried while backup is active');
    assert.equal(backup.methods().filter((m) => m === 'eth_blockNumber').length,
      backupCallsAfterFailover + 1);
  } finally {
    rotating.destroy();
    await primary.close();
    await backup.close();
  }
});

test('all endpoints failing reports a scrubbed error', async () => {
  const secret = 'SUPERSECRETKEY123';
  const first = await startRpcServer({ mode: 'http503' });
  const second = await startRpcServer({ mode: 'http503' });
  const secretUrl1 = `${first.url}/v2/${secret}?token=${secret}`;
  const secretUrl2 = `${second.url}/v2/${secret}?token=${secret}`;
  const provider = makeProvider([secretUrl1, secretUrl2], { chainId: 42161, timeoutMs: 300 });
  try {
    await assert.rejects(provider.getBlockNumber(), (error) => {
      assert.equal(error.code, 'RPC_FAILOVER_EXHAUSTED');
      assert.match(error.message, /all 2 RPC endpoint\(s\) failed/);
      assert.ok(!error.message.includes(secret), 'secret must not leak into the error');
      assert.ok(error.message.includes(first.url), 'redacted host is still reported');
      return true;
    });
  } finally {
    provider.destroy();
    await first.close();
    await second.close();
  }
});

test('contractState decodes ABI responses through failover', async () => {
  const wrong = await startRpcServer({ chainId: 421614 });
  const right = await startRpcServer({ chainId: 42161, blockNumber: 321 });
  const provider = makeProvider([wrong.url, right.url], { chainId: 42161, timeoutMs: 500 });
  const address = '0x' + 'ab'.repeat(20);
  try {
    const state = await contractState(provider, address);
    assert.equal(state.configured, true);
    assert.equal(state.address, address);
    assert.equal(state.owner, OWNER);
    assert.equal(state.paused, false);
    assert.equal(state.aavePool, AAVE);
    assert.equal(state.uniswapV3Router, ROUTER);
    assert.equal(state.balancerVault, VAULT);
    assert.equal(state.supportsRelay, true);
    assert.equal(state.supportsRescueEth, true);
    assert.equal(provider.activeEndpoint, right.url);
  } finally {
    provider.destroy();
    await wrong.close();
    await right.close();
  }
});

test('/health and /contract use failover endpoints and never expose RPC secrets', async () => {
  const rpcServer = await startRpcServer({ chainId: 42161, blockNumber: 321 });
  const secret = 'HEALTHSECRETTOKEN';
  const envKeys = Object.keys(process.env).filter((k) => (
    /^(ALCHEMY_|RPC_URL|ARB_RPC_URL|ARBITRUM_RPC_URL|RPC_FALLBACKS|CHAIN_ID|FLASH_CONTRACT_ADDRESS|RPC_TIMEOUT_MS)/.test(k)
  ));
  const savedEnv = Object.fromEntries(envKeys.map((k) => [k, process.env[k]]));
  for (const key of envKeys) delete process.env[key];
  process.env.RPC_URL = `${rpcServer.url}/v2/${secret}?token=${secret}`;
  process.env.CHAIN_ID = '42161';
  process.env.FLASH_CONTRACT_ADDRESS = '0x' + '12'.repeat(20);
  process.env.RPC_TIMEOUT_MS = '1000';

  let mod;
  let httpServer;
  try {
    mod = await import(`../src/index.js?health-redaction=${Date.now()}`);
    httpServer = await new Promise((resolve, reject) => {
      const srv = mod.app.listen(0, '127.0.0.1', () => resolve(srv));
      srv.once('error', reject);
    });
    const base = `http://127.0.0.1:${httpServer.address().port}`;

    const healthRes = await fetch(`${base}/health`);
    const health = await healthRes.json();
    assert.equal(healthRes.status, 200);
    assert.equal(health.ok, true);
    assert.equal(health.rpc, rpcServer.url);
    assert.equal(health.rpcEndpoints, 1 + PUBLIC_ARB_RPCS.length);
    assert.equal(health.chain.chainId, 42161);
    assert.equal(health.chain.block, 321);
    assert.equal(health.chain.isArbitrum, true);
    assert.ok(!JSON.stringify(health).includes(secret));

    const contractRes = await fetch(`${base}/contract`);
    const contract = await contractRes.json();
    assert.equal(contractRes.status, 200);
    assert.equal(contract.configured, true);
    assert.equal(contract.owner, OWNER);
    assert.equal(contract.supportsRelay, true);
    assert.ok(!JSON.stringify(contract).includes(secret));
  } finally {
    if (httpServer) {
      httpServer.closeAllConnections?.();
      await new Promise((resolve) => httpServer.close(resolve));
    }
    if (mod?.provider) mod.provider.destroy();
    for (const key of Object.keys(process.env)) {
      if (/^(ALCHEMY_|RPC_URL|ARB_RPC_URL|ARBITRUM_RPC_URL|RPC_FALLBACKS|CHAIN_ID|FLASH_CONTRACT_ADDRESS|RPC_TIMEOUT_MS)/.test(key)) {
        delete process.env[key];
      }
    }
    Object.assign(process.env, savedEnv);
    await rpcServer.close();
  }
});

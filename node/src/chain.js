// chain.js — ethers.js v6 reads/writes against the deployed NexusFlashReceiver.
//
// Read-only by default (owner/pause/immutables + chain health). Execution goes
// through the same contract the Python engine and the Gelato relay path use — the
// Node server never re-implements the on-chain logic, it just drives it.
import { ethers } from 'ethers';
import { isValidRpc, redactRpc } from './rpc.js';

// Minimal ABI — only what the server reads/builds. Full ABI lives in the contract.
export const NEXUS_ABI = [
  'function owner() view returns (address)',
  'function paused() view returns (bool)',
  'function AAVE_POOL() view returns (address)',
  'function UNISWAP_V3_ROUTER() view returns (address)',
  'function BALANCER_VAULT() view returns (address)',
  'function initiateFlashLoan(address asset, uint256 amount, bytes encodedSteps)',
  'function initiateFlashLoanRelay(address asset, uint256 amount, bytes encodedSteps, uint256 maxFee)',
];

const DEFAULT_TIMEOUT_MS = 8000;

// Scrub raw RPC URLs (which may embed API keys) from error messages before
// they reach logs or HTTP responses.
function sanitizeMessage(value, urls) {
  let message = String(value == null ? 'unknown error' : value);
  for (const url of urls) {
    if (url) message = message.split(url).join(redactRpc(url));
  }
  return message.replace(/https?:\/\/[^\s'"`)]+/gi, (found) => redactRpc(found));
}

function normalizeUrls(rpcUrlsOrUrl) {
  const raw = Array.isArray(rpcUrlsOrUrl) ? rpcUrlsOrUrl : [rpcUrlsOrUrl];
  if (raw.length === 0) throw new Error('at least one RPC URL is required');
  const urls = [];
  const seen = new Set();
  for (const candidate of raw) {
    if (!isValidRpc(candidate)) {
      throw new Error(`invalid RPC URL: ${redactRpc(candidate)}`);
    }
    const url = candidate.trim();
    if (!seen.has(url)) {
      seen.add(url);
      urls.push(url);
    }
  }
  return urls;
}

/**
 * FailoverProvider — an ethers AbstractProvider backed by an ordered list of
 * JSON-RPC endpoints.
 *
 * Requests go to the active endpoint; on timeout, transport error, JSON-RPC
 * error or wrong-chain detection the provider rotates to the next endpoint.
 * Each endpoint is verified once against `expectedChainId` (eth_chainId) and
 * skipped afterwards if it reports the wrong chain.
 */
export class FailoverProvider extends ethers.AbstractProvider {
  constructor(urls, options = {}) {
    // Disable AbstractProvider's 250ms response cache so failover/rotation is
    // observed immediately and reads are never served stale after an error.
    super(undefined, { cacheTimeout: -1 });

    if (!Array.isArray(urls) || urls.length === 0) {
      throw new Error('FailoverProvider requires at least one RPC URL');
    }
    const timeoutMs = options.timeoutMs == null ? DEFAULT_TIMEOUT_MS : Number(options.timeoutMs);
    if (!Number.isFinite(timeoutMs) || timeoutMs <= 0) {
      throw new Error(`invalid RPC timeoutMs: ${options.timeoutMs}`);
    }

    let expectedChainId = null;
    if (options.chainId != null) {
      try {
        expectedChainId = BigInt(options.chainId);
      } catch {
        throw new Error(`invalid chainId for RPC failover: ${options.chainId}`);
      }
    }

    this._urls = urls.slice();
    this._expectedChainId = expectedChainId;
    this._active = 0;
    this._verifyPromises = new Map();
    this._invalid = new Set();
    this._lastTransportErrors = new Map();

    this._providers = this._urls.map((url, index) => {
      const request = new ethers.FetchRequest(url);
      request.timeout = timeoutMs;
      const provider = new ethers.JsonRpcProvider(request, undefined, { cacheTimeout: -1 });
      // JsonRpcProvider's background bootstrap emits "error" on a dead node;
      // keep that from becoming an unhandled EventEmitter error. Failover is
      // driven synchronously by _perform below, not by this event.
      provider.on('error', (error) => {
        this._lastTransportErrors.set(index, sanitizeMessage(error?.message ?? error, this._urls));
      });
      return provider;
    });
  }

  get endpointCount() {
    return this._urls.length;
  }

  get activeEndpoint() {
    return this._urls[this._active];
  }

  get activeRpc() {
    return redactRpc(this._urls[this._active]);
  }

  async _ensureChain(index) {
    if (this._expectedChainId == null) return;
    if (this._invalid.has(index)) {
      throw new Error(`wrong chain at ${redactRpc(this._urls[index])}`);
    }
    let pending = this._verifyPromises.get(index);
    if (!pending) {
      pending = (async () => {
        const network = await this._providers[index].getNetwork();
        if (network.chainId !== this._expectedChainId) {
          this._invalid.add(index);
          throw new Error(
            `wrong chain ${network.chainId} (expected ${this._expectedChainId}) ` +
            `at ${redactRpc(this._urls[index])}`,
          );
        }
        return true;
      })();
      this._verifyPromises.set(index, pending);
      pending.catch(() => {
        if (this._verifyPromises.get(index) === pending) {
          this._verifyPromises.delete(index);
        }
      });
    }
    await pending;
  }

  // Mirrors ethers' FallbackProvider._translatePerform so every AbstractProvider
  // request maps onto the same high-level method on the underlying provider.
  async _translatePerform(provider, req) {
    switch (req.method) {
      case 'broadcastTransaction':
        return await provider.broadcastTransaction(req.signedTransaction);
      case 'call':
        return await provider.call(Object.assign({}, req.transaction, { blockTag: req.blockTag }));
      case 'chainId':
        return (await provider.getNetwork()).chainId;
      case 'estimateGas':
        return await provider.estimateGas(req.transaction);
      case 'getBalance':
        return await provider.getBalance(req.address, req.blockTag);
      case 'getBlock': {
        const block = ('blockHash' in req) ? req.blockHash : req.blockTag;
        return await provider.getBlock(block, req.includeTransactions);
      }
      case 'getBlockNumber':
        return await provider.getBlockNumber();
      case 'getCode':
        return await provider.getCode(req.address, req.blockTag);
      case 'getGasPrice':
        return (await provider.getFeeData()).gasPrice;
      case 'getPriorityFee':
        return (await provider.getFeeData()).maxPriorityFeePerGas;
      case 'getLogs':
        return await provider.getLogs(req.filter);
      case 'getStorage':
        return await provider.getStorage(req.address, req.position, req.blockTag);
      case 'getTransaction':
        return await provider.getTransaction(req.hash);
      case 'getTransactionCount':
        return await provider.getTransactionCount(req.address, req.blockTag);
      case 'getTransactionReceipt':
        return await provider.getTransactionReceipt(req.hash);
      case 'getTransactionResult':
        return await provider.getTransactionResult(req.hash);
      default:
        throw new Error(`unsupported RPC method: ${String(req.method)}`);
    }
  }

  async _perform(req) {
    const count = this._providers.length;
    const start = this._active;
    const failures = [];
    for (let attempt = 0; attempt < count; attempt++) {
      const index = (start + attempt) % count;
      try {
        await this._ensureChain(index);
        const result = await this._translatePerform(this._providers[index], req);
        this._active = index;
        return result;
      } catch (error) {
        failures.push(
          `${redactRpc(this._urls[index])}: ${sanitizeMessage(error?.message ?? error, this._urls)}`,
        );
        if (this._active === index) {
          this._active = (index + 1) % count;
        }
      }
    }
    const error = new Error(`all ${count} RPC endpoint(s) failed: ${failures.join('; ')}`);
    error.code = 'RPC_FAILOVER_EXHAUSTED';
    throw error;
  }

  async _detectNetwork() {
    const chainId = await this._perform({ method: 'chainId' });
    return ethers.Network.from(chainId);
  }

  destroy() {
    for (const provider of this._providers) {
      provider.destroy();
    }
    super.destroy();
  }
}

export function makeProvider(rpcUrlsOrUrl, options = {}) {
  const urls = normalizeUrls(rpcUrlsOrUrl);
  return new FailoverProvider(urls, options);
}

export async function chainHealth(provider, expectedChainId = 42161) {
  const net = await provider.getNetwork();
  const block = await provider.getBlockNumber();
  const chainId = Number(net.chainId);
  return { chainId, block, isArbitrum: chainId === expectedChainId };
}

export async function contractState(provider, address) {
  if (!address) return { configured: false };
  const c = new ethers.Contract(address, NEXUS_ABI, provider);
  const [owner, paused, aave, router, vault, code] = await Promise.all([
    c.owner(),
    c.paused(),
    c.AAVE_POOL(),
    c.UNISWAP_V3_ROUTER(),
    c.BALANCER_VAULT(),
    provider.getCode(address),
  ]);
  const bytecode = code.toLowerCase();
  return {
    configured: true,
    address,
    owner,
    paused,
    aavePool: aave,
    uniswapV3Router: router,
    balancerVault: vault,
    // selector presence: initiateFlashLoan (e95437aa) + relay (d55c394c)
    supportsRelay: bytecode.includes('d55c394c'),
    supportsRescueEth: bytecode.includes('a0558c3f'),
  };
}

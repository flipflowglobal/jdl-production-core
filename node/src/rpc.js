// rpc.js — canonical RPC endpoint builder for the Node server.
//
// Mirrors python/jdl_flash/rpc_endpoints.py so the Python engine, `jdl
// integrate`, and the Node API all try the same endpoints in the same order.
// Pure and dependency-free so it can be imported anywhere (including tests).

export const ALCHEMY_ARB_URL = 'https://arb-mainnet.g.alchemy.com/v2/{}';
export const MAINNET_CHAIN_ID = 42161;
export const SEPOLIA_CHAIN_ID = 421614;

// Public Arbitrum One endpoints, verified live (eth_chainId -> 0xa4b1).
// Keep in sync with python/jdl_flash/rpc_endpoints.py.
export const PUBLIC_ARB_RPCS = Object.freeze([
  'https://arb1.arbitrum.io/rpc',
  'https://arbitrum-one-rpc.publicnode.com',
  'https://arbitrum.drpc.org',
  'https://1rpc.io/arb',
  'https://arbitrum-one.public.blastapi.io',
]);

// Public Arbitrum Sepolia endpoints (chainId 421614), verified live.
export const PUBLIC_ARB_SEPOLIA_RPCS = Object.freeze([
  'https://sepolia-rollup.arbitrum.io/rpc',
  'https://arbitrum-sepolia-rpc.publicnode.com',
  'https://arbitrum-sepolia.drpc.org',
  'https://arbitrum-sepolia.gateway.tenderly.co',
]);

// Backwards-compatible alias for the primary mainnet public endpoint.
export const PUBLIC_ARB_RPC = PUBLIC_ARB_RPCS[0];

const NON_NUMERIC_SUFFIX_SORT_KEY = 10 ** 9;
const RESERVED_RPC_NAMES = new Set(['RPC_URL_SEPOLIA']);

function envFirst(env, ...names) {
  for (const name of names) {
    const raw = env[name];
    if (raw == null) continue;
    const value = String(raw).trim();
    if (value) return value;
  }
  return '';
}

export function isValidRpc(url) {
  if (typeof url !== 'string') return false;
  const stripped = url.trim();
  if (!stripped) return false;
  const low = stripped.toLowerCase();
  if (low.includes('your_alchemy') || low.includes('your_key')) return false;
  return !/\s/.test(stripped);
}

export function envChainId(env = {}) {
  const raw = env.CHAIN_ID == null ? '' : String(env.CHAIN_ID).trim();
  if (!raw) return MAINNET_CHAIN_ID;
  if (!/^[+-]?\d+$/.test(raw)) return MAINNET_CHAIN_ID;
  const parsed = Number(raw);
  return Number.isSafeInteger(parsed) ? parsed : MAINNET_CHAIN_ID;
}

export function publicRpcEndpoints(chainId = MAINNET_CHAIN_ID) {
  return chainId === SEPOLIA_CHAIN_ID ? PUBLIC_ARB_SEPOLIA_RPCS : PUBLIC_ARB_RPCS;
}

export function publicRpcEndpointsForEnv(env = {}) {
  return publicRpcEndpoints(envChainId(env));
}

function suffixSortKey(suffix, name) {
  const numeric = /^\d+$/.test(suffix) ? Number(suffix) : NON_NUMERIC_SUFFIX_SORT_KEY;
  return { numeric, name };
}

function compareSortKeys(a, b) {
  if (a.numeric !== b.numeric) return a.numeric - b.numeric;
  if (a.name < b.name) return -1;
  if (a.name > b.name) return 1;
  return 0;
}

export function buildRpcEndpoints(env = process.env) {
  const values = env || {};
  const chainId = envChainId(values);
  const isSepolia = chainId === SEPOLIA_CHAIN_ID;
  const publics = publicRpcEndpoints(chainId);
  const publicSet = new Set(publics);
  const eps = [];

  // 1) Alchemy (mainnet only): dedicated key group, then every ALCHEMY_KEY_*.
  if (!isSepolia) {
    const alch = envFirst(values, 'ALCHEMY_ARB_KEY', 'ALCHEMY_ARBITRUM_KEY');
    if (alch) {
      const url = ALCHEMY_ARB_URL.replace('{}', alch);
      if (isValidRpc(url)) eps.push(url);
    }
    const extraAlch = [];
    for (const [name, raw] of Object.entries(values)) {
      if (!name.startsWith('ALCHEMY_KEY_') || raw == null) continue;
      const key = String(raw).trim();
      if (!key) continue;
      const url = ALCHEMY_ARB_URL.replace('{}', key);
      if (isValidRpc(url)) {
        extraAlch.push({ key: suffixSortKey(name.slice('ALCHEMY_KEY_'.length), name), url });
      }
    }
    extraAlch.sort((a, b) => compareSortKeys(a.key, b.key));
    for (const { url } of extraAlch) eps.push(url);
  }

  // 2) Explicit URL group, chain-specific Sepolia slot, then numbered RPC_URLn.
  const rpc = envFirst(values, 'RPC_URL', 'ARBITRUM_RPC_URL', 'ARB_RPC_URL');
  if (isValidRpc(rpc)) eps.push(rpc.trim());
  if (isSepolia) {
    const sep = envFirst(values, 'RPC_URL_SEPOLIA');
    if (isValidRpc(sep)) eps.push(sep.trim());
  }
  const numbered = [];
  for (const [name, raw] of Object.entries(values)) {
    if (!name.startsWith('RPC_URL') || name === 'RPC_URL' || RESERVED_RPC_NAMES.has(name)) continue;
    if (raw == null || !isValidRpc(String(raw))) continue;
    numbered.push({
      key: suffixSortKey(name.slice('RPC_URL'.length), name),
      url: String(raw).trim(),
    });
  }
  numbered.sort((a, b) => compareSortKeys(a.key, b.key));
  for (const { url } of numbered) eps.push(url);

  // 3) RPC_FALLBACKS comma list.
  const fallbacks = envFirst(values, 'RPC_FALLBACKS');
  if (fallbacks) {
    for (const item of fallbacks.split(',')) {
      if (isValidRpc(item)) eps.push(item.trim());
    }
  }

  // 4) Dedupe user endpoints, dropping any user-listed public URL, then append
  //    the full built-in public pool in canonical order (always last).
  const seen = new Set();
  const out = [];
  for (const url of eps) {
    if (publicSet.has(url) || seen.has(url)) continue;
    seen.add(url);
    out.push(url);
  }
  out.push(...publics);
  return out;
}

// Show only scheme + host: strips API-key paths, query strings and credentials
// before a URL is logged or returned by the HTTP API.
export function redactRpc(url) {
  if (typeof url !== 'string' || !url.trim()) return '(none)';
  try {
    const parsed = new URL(url.trim());
    return `${parsed.protocol}//${parsed.host}`;
  } catch {
    return '(invalid rpc url)';
  }
}

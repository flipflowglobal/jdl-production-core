#!/usr/bin/env node
// Rebuild python/jdl_flash/artifacts/NexusFlashReceiver.json — the bytecode + ABI
// that deploy_receiver.py / deploy_gelato.py broadcast — WITHOUT Hardhat.
//
// Why this exists: Hardhat cannot load on Termux/Android (HH18: its native
// helper package has no Android build), so on the device that deploys, the
// artifact could only be regenerated elsewhere. This script drives the very same
// compiler Hardhat downloads (soljson v0.8.20, the wasm build) with
// hardhat.config.js's exact settings:
//
//   solc 0.8.20 · optimizer on, 200 runs · viaIR · evmVersion "paris"
//   (Hardhat 2's default target for 0.8.20; solc's own default is shanghai)
//
// and Hardhat's source naming (contracts/…, @openzeppelin/… from node_modules),
// so its output is byte-identical to `npx hardhat compile`'s. Verified against
// the artifact Hardhat produced for the previous receiver: identical bytecode
// and ABI.
//
// Usage (from contracts/):
//   node scripts/build-deploy-artifact.js [out.json]
// Default out: ../python/jdl_flash/artifacts/NexusFlashReceiver.json
//
// The compiler is looked up in this order:
//   $SOLJSON (path to a soljson-v0.8.20+commit.a1b79de6.js)
//   ~/.cache/hardhat-nodejs/compilers-v2/wasm/soljson-v0.8.20+commit.a1b79de6.js
//   node_modules/solc/soljson.js (accepted only if it is the 0.8.20 build)
'use strict';
const fs = require('fs');
const path = require('path');
const os = require('os');

const ROOT = path.resolve(__dirname, '..');                 // contracts/
const OUT = path.resolve(process.argv[2] ||
  path.join(ROOT, '..', 'python', 'jdl_flash', 'artifacts', 'NexusFlashReceiver.json'));
const WANT = '0.8.20+commit.a1b79de6';

function findSoljson() {
  const candidates = [
    process.env.SOLJSON,
    path.join(os.homedir(), '.cache/hardhat-nodejs/compilers-v2/wasm', `soljson-v${WANT}.js`),
    path.join(ROOT, 'node_modules/solc/soljson.js'),
  ].filter(Boolean);
  for (const c of candidates) if (fs.existsSync(c)) return c;
  throw new Error(`no soljson v${WANT} found; set SOLJSON=/path/to/soljson-v${WANT}.js`);
}

const solc = require(path.join(ROOT, 'node_modules/solc/wrapper.js'))(require(findSoljson()));
if (!solc.version().startsWith(WANT)) {
  throw new Error(`compiler is ${solc.version()}, need ${WANT} (hardhat.config.js) — set SOLJSON`);
}

// Collect the receiver and everything it imports, named exactly as Hardhat names them.
const sources = {};
function add(name) {
  if (sources[name]) return;
  const file = name.startsWith('@') ? path.join(ROOT, 'node_modules', name) : path.join(ROOT, name);
  const content = fs.readFileSync(file, 'utf8');
  sources[name] = { content };
  for (const m of content.matchAll(/^\s*import\s+(?:[^"']*from\s+)?["']([^"']+)["']/gm)) {
    let dep = m[1];
    if (dep.startsWith('.')) dep = path.posix.normalize(path.posix.join(path.posix.dirname(name), dep));
    add(dep);
  }
}
add('contracts/NexusFlashReceiver.sol');

const input = {
  language: 'Solidity',
  sources,
  settings: {
    optimizer: { enabled: true, runs: 200 },
    viaIR: true,
    evmVersion: 'paris',
    outputSelection: { '*': { '*': ['abi', 'evm.bytecode.object'] } },
  },
};
const out = JSON.parse(solc.compile(JSON.stringify(input)));
const errors = (out.errors || []).filter((e) => e.severity === 'error');
for (const e of errors) console.error(e.formattedMessage);
if (errors.length) process.exit(1);

const c = out.contracts['contracts/NexusFlashReceiver.sol'].NexusFlashReceiver;
fs.writeFileSync(OUT, JSON.stringify(
  { contract: 'NexusFlashReceiver', bytecode: '0x' + c.evm.bytecode.object, abi: c.abi }, null, 2) + '\n');
console.log(`wrote ${OUT} (${c.evm.bytecode.object.length / 2} bytes, solc ${solc.version()})`);

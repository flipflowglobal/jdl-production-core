#!/usr/bin/env node
// compile-check.js — compile every Solidity source with solc-js.
//
// Hardhat's compiler cannot run on hosts without the published native
// @nomicfoundation/solidity-analyzer binding (Android/Termux is one such host;
// Hardhat reports the missing N-API module as HH18). This script provides the
// same compile verification with the solc-js compiler that ships in
// node_modules, so the contracts can still be type-checked and ABI-verified on
// those hosts.
//
// It does NOT replace the Hardhat/Foundry test suites: it compiles, it does not
// deploy or execute tests.
//
// Usage:
//   node scripts/compile-check.js            # production contracts only
//   node scripts/compile-check.js --with-tests  # + Foundry test sources
'use strict';

const fs = require('node:fs');
const path = require('node:path');
const solc = require('solc');

const PROJECT_ROOT = path.resolve(__dirname, '..');
const WITH_TESTS = process.argv.includes('--with-tests');

const REMAPPINGS = [['forge-std/', path.join(PROJECT_ROOT, 'lib', 'forge-std', 'src') + path.sep]];

function walk(dir, suffix) {
  const out = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) out.push(...walk(full, suffix));
    else if (entry.name.endsWith(suffix)) out.push(full);
  }
  return out;
}

function collectSources() {
  const roots = [path.join(PROJECT_ROOT, 'contracts')];
  if (WITH_TESTS) roots.push(path.join(PROJECT_ROOT, 'test'));
  const files = roots.flatMap((root) => (fs.existsSync(root) ? walk(root, '.sol') : []));
  const sources = {};
  for (const file of files.sort()) {
    const sourceName = path.relative(PROJECT_ROOT, file).split(path.sep).join('/');
    sources[sourceName] = { content: fs.readFileSync(file, 'utf8') };
  }
  return sources;
}

function resolveImport(importPath) {
  for (const [prefix, target] of REMAPPINGS) {
    if (importPath.startsWith(prefix)) {
      const file = path.join(target, importPath.slice(prefix.length));
      return fs.existsSync(file) ? { contents: fs.readFileSync(file, 'utf8') } : { error: `not found: ${file}` };
    }
  }
  const candidates = [];
  if (importPath.startsWith('.')) {
    // The compiler normalises relative imports to a source-unit name before
    // calling the callback; resolve them against the project root.
    candidates.push(path.resolve(PROJECT_ROOT, importPath));
  } else if (importPath.startsWith('@')) {
    candidates.push(path.resolve(PROJECT_ROOT, 'node_modules', importPath));
  } else {
    candidates.push(path.resolve(PROJECT_ROOT, importPath));
    candidates.push(path.resolve(PROJECT_ROOT, 'node_modules', importPath));
  }
  for (const candidate of candidates) {
    if (fs.existsSync(candidate) && fs.statSync(candidate).isFile()) {
      return { contents: fs.readFileSync(candidate, 'utf8') };
    }
  }
  return { error: `not found: ${importPath}` };
}

function main() {
  const sources = collectSources();
  const sourceCount = Object.keys(sources).length;
  if (sourceCount === 0) {
    console.error('compile-check: no Solidity sources found');
    process.exit(1);
  }

  const input = {
    language: 'Solidity',
    sources,
    settings: {
      optimizer: { enabled: true, runs: 200 },
      viaIR: true,
      outputSelection: {
        '*': { '*': ['abi', 'evm.bytecode.object', 'evm.deployedBytecode.object'] },
      },
    },
  };

  const started = process.hrtime.bigint();
  const output = JSON.parse(solc.compile(JSON.stringify(input), { import: resolveImport }));
  const elapsedMs = Number(process.hrtime.bigint() - started) / 1e6;

  const errors = (output.errors || []).filter((e) => e.severity === 'error');
  const warnings = (output.errors || []).filter((e) => e.severity === 'warning');

  for (const warning of warnings) {
    console.warn(`warning: ${warning.formattedMessage.trim()}`);
  }
  for (const error of errors) {
    console.error(`error: ${error.formattedMessage.trim()}`);
  }

  const contracts = output.contracts || {};
  let contractCount = 0;
  const rows = [];
  for (const [sourceName, byName] of Object.entries(contracts)) {
    for (const [name, artifact] of Object.entries(byName)) {
      contractCount += 1;
      const deployed = artifact.evm.deployedBytecode.object || '';
      const runtimeBytes = deployed.length / 2;
      if (runtimeBytes > 24576) {
        errors.push({ formattedMessage: `${sourceName}:${name} runtime is ${runtimeBytes} bytes (> EIP-170 24576)` });
      }
      rows.push({ sourceName, name, runtimeBytes });
    }
  }

  console.log(`solc ${solc.version()}`);
  console.log(`sources: ${sourceCount}, contracts: ${contractCount}, warnings: ${warnings.length}, errors: ${errors.length}, ${elapsedMs.toFixed(0)} ms`);
  rows.sort((a, b) => b.runtimeBytes - a.runtimeBytes);
  for (const row of rows.slice(0, 12)) {
    console.log(`  ${row.sourceName}:${row.name} — ${row.runtimeBytes} bytes runtime`);
  }

  if (errors.length > 0) {
    console.error(`compile-check FAILED with ${errors.length} error(s)`);
    process.exit(1);
  }
  if (contractCount === 0) {
    console.error('compile-check FAILED: compiler produced no contracts');
    process.exit(1);
  }
  console.log('compile-check OK');
}

main();

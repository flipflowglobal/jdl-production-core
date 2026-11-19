#!/usr/bin/env node
// solcjs-cli.js — a minimal `solc` CLI shim backed by the solc-js compiler in
// node_modules, so Foundry can compile and execute tests on hosts where no
// native solc build exists (Android/Termux is one). Foundry drives the compiler
// through `--standard-json`; this shim implements exactly that interface plus
// `--version`.
//
// Usage (Foundry):
//   forge test --use ./scripts/solcjs-cli.js
'use strict';

const fs = require('node:fs');
const path = require('node:path');
const solc = require('solc');

const PROJECT_ROOT = path.resolve(__dirname, '..');

function resolveImport(importPath) {
  const candidates = [];
  if (importPath.startsWith('.')) {
    candidates.push(path.resolve(PROJECT_ROOT, importPath));
  } else {
    candidates.push(path.resolve(PROJECT_ROOT, importPath));
    candidates.push(path.resolve(PROJECT_ROOT, 'node_modules', importPath));
    candidates.push(path.resolve(PROJECT_ROOT, 'lib', importPath));
  }
  for (const candidate of candidates) {
    if (fs.existsSync(candidate) && fs.statSync(candidate).isFile()) {
      return { contents: fs.readFileSync(candidate, 'utf8') };
    }
  }
  return { error: `not found: ${importPath}` };
}

function main() {
  const args = process.argv.slice(2);
  if (args.includes('--version')) {
    process.stdout.write(`solc, the solidity compiler commandline interface\nVersion: ${solc.version()}\n`);
    return;
  }
  if (!args.includes('--standard-json')) {
    process.stderr.write('solcjs-cli: only --standard-json and --version are supported\n');
    process.exit(2);
  }
  const input = fs.readFileSync(0, 'utf8');
  // solc-js is synchronous and emits warnings on stderr through its wrapper;
  // compile() itself returns the JSON string.
  const output = solc.compile(input, { import: resolveImport });
  process.stdout.write(output);
}

main();

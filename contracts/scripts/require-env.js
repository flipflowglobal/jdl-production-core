// Fail loudly unless every named environment variable is set and non-blank.
//
// `npm run test:fork` runs this first: hardhat.config.js only forks Arbitrum One
// when ARB_RPC_URL is set, and test/fork-flash.test.js skips itself otherwise —
// so without this guard a missing ARB_RPC_URL turns the fork suite into
// "0 passing, 7 pending" with exit code 0, a green run that tested nothing.
//
// Usage: node scripts/require-env.js NAME [NAME ...]
const names = process.argv.slice(2);
if (names.length === 0) {
  console.error("require-env.js: name at least one environment variable to require");
  process.exit(2);
}
const missing = names.filter((name) => !(process.env[name] || "").trim());
if (missing.length > 0) {
  console.error(`✗ ${missing.join(", ")} must be set for this command.`);
  if (missing.includes("ARB_RPC_URL")) {
    console.error("  The mainnet-fork suite forks live Arbitrum One state through it, e.g.:");
    console.error("    ARB_RPC_URL=https://arb1.arbitrum.io/rpc npm run test:fork");
  }
  process.exit(1);
}

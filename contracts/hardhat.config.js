// Plugins are required individually rather than via @nomicfoundation/hardhat-toolbox.
// The toolbox is a meta-package whose `latest` tag (v7) is a deprecation stub that
// works with neither Hardhat 2 nor 3 and exits non-zero on load; requiring only the
// three plugins this project actually uses removes that whole class of breakage and
// drops the unused typechain/ts-node/coverage/gas-reporter peer tree it pulls in.
require("@nomicfoundation/hardhat-ethers");        // hre.ethers (deploy scripts + tests)
require("@nomicfoundation/hardhat-chai-matchers"); // revertedWithCustomError in test/
require("@nomicfoundation/hardhat-network-helpers");

const { loadRuntimeEnv, isPlaceholder } = require("./load-env");
const ENV_FILES = loadRuntimeEnv();

const PRIVATE_KEY = !isPlaceholder(process.env.PRIVATE_KEY) ? process.env.PRIVATE_KEY : "";
const RPC_CANDIDATES = [process.env.ARB_RPC_URL, process.env.RPC_URL];
const ARB_RPC_URL = RPC_CANDIDATES.find((url) => url && !isPlaceholder(url))
  || "https://arb1.arbitrum.io/rpc";
const ACCOUNTS = PRIVATE_KEY ? [PRIVATE_KEY] : [];

// Optional pinned fork block for reproducible mainnet-fork tests.
// Override with FORK_BLOCK=<n>; falls back to latest when unset.
const forkBlock = process.env.FORK_BLOCK ? parseInt(process.env.FORK_BLOCK, 10) : NaN;
const FORK_BLOCK = Number.isInteger(forkBlock) && forkBlock > 0 ? forkBlock : undefined;

module.exports = {
  solidity: {
    version: "0.8.20",
    settings: {
      optimizer: { enabled: true, runs: 200 },
      viaIR: true,
    },
  },
  networks: {
    // Forked Arbitrum One for crypto-moving dry-run tests (no real funds).
    hardhat: {
      chainId: 42161,
      forking: {
        url: ARB_RPC_URL,
        ...(FORK_BLOCK ? { blockNumber: FORK_BLOCK } : {}),
      },
    },
    ethereum: {
      url: process.env.ETH_RPC_URL || "",
      accounts: ACCOUNTS,
    },
    arbitrum: {
      url: ARB_RPC_URL,
      accounts: ACCOUNTS,
    },
    polygon: {
      url: process.env.POLYGON_RPC_URL || "",
      accounts: ACCOUNTS,
    },
    bsc: {
      url: process.env.BSC_RPC_URL || "",
      accounts: ACCOUNTS,
    },
    optimism: {
      url: process.env.OPTIMISM_RPC_URL || "",
      accounts: ACCOUNTS,
    },
    avalanche: {
      url: process.env.AVALANCHE_RPC_URL || "",
      accounts: ACCOUNTS,
    },
  },
};

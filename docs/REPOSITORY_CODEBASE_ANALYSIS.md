# jdl-production-core Repository Codebase Analysis

Generated repository inventory: every file tracked by git (`git ls-files`).

Regenerate with `python3 scripts/repo-inventory.py`; `--check` fails when this
document no longer matches the index.

## File Tree

```
.
├── .github
│   ├── workflows
│   │   ├── ci.yml
│   │   ├── release.yml
│   │   └── security.yml
│   └── dependabot.yml
├── contracts
│   ├── contracts
│   │   ├── interfaces
│   │   │   ├── IAaveV3Pool.sol
│   │   │   ├── IBalancerVault.sol
│   │   │   ├── ICurvePool.sol
│   │   │   ├── IUniswapV3Router.sol
│   │   │   └── IV3StylePool.sol
│   │   ├── testnet
│   │   │   ├── MockAavePool.sol
│   │   │   ├── MockERC20.sol
│   │   │   └── MockV3Router.sol
│   │   ├── ArbitrageLib.sol
│   │   ├── FlashZeroGas.sol
│   │   ├── NexusFlashReceiver.sol
│   │   └── ProfitPaymaster.sol
│   ├── scripts
│   │   ├── build-deploy-artifact.js
│   │   ├── deploy-arb-lib.js
│   │   ├── deploy-flash-receiver.js
│   │   └── require-env.js
│   ├── test
│   │   ├── fork-flash.test.js
│   │   ├── NexusFlashReceiver.t.sol
│   │   ├── NexusFlashReceiverInvariant.t.sol
│   │   ├── PoolSwap.t.sol
│   │   ├── ProfitPaymaster.t.sol
│   │   └── testnet-mock-flash.test.js
│   ├── .gitignore
│   ├── foundry.toml
│   ├── hardhat.config.js
│   ├── LICENSE
│   ├── package-lock.json
│   ├── package.json
│   └── README.md
├── docs
│   ├── REPOSITORY_CODEBASE_ANALYSIS.md
│   ├── SEPOLIA_DRYRUN.md
│   ├── TERMUX_DEEPDIVE.md
│   ├── TERMUX_WALKTHROUGH.md
│   └── USERLAND.md
├── node
│   ├── src
│   │   ├── chain.js
│   │   ├── hotpath.js
│   │   ├── index.js
│   │   └── rpc.js
│   ├── test
│   │   ├── hotpath.test.js
│   │   ├── rpc_failover.test.js
│   │   └── scan_validation.test.js
│   ├── package-lock.json
│   └── package.json
├── python
│   ├── jdl_flash
│   │   ├── artifacts
│   │   │   ├── MockV3Router.json
│   │   │   └── NexusFlashReceiver.json
│   │   ├── __init__.py
│   │   ├── _paths.py
│   │   ├── advanced_math.py
│   │   ├── bot_swarm.py
│   │   ├── broadcast_guard.py
│   │   ├── cli.py
│   │   ├── config.py
│   │   ├── connectivity.py
│   │   ├── deploy_gelato.py
│   │   ├── deploy_mock_router.py
│   │   ├── deploy_receiver.py
│   │   ├── dryrun.py
│   │   ├── dryrun_tui.py
│   │   ├── edge_reality.py
│   │   ├── engine_daemon.py
│   │   ├── env_autowire.py
│   │   ├── flash_loan_engine.py
│   │   ├── flash_pro.py
│   │   ├── fx_engine.py
│   │   ├── fx_patterns.py
│   │   ├── gelato_relay.py
│   │   ├── golive.py
│   │   ├── integrate.py
│   │   ├── learning_loop.py
│   │   ├── loan_optimizer.py
│   │   ├── mainnet_sim.py
│   │   ├── market_analysis.py
│   │   ├── ops.py
│   │   ├── paper_account.py
│   │   ├── paper_decision.py
│   │   ├── paths.py
│   │   ├── pattern_recognition.py
│   │   ├── platform_detect.py
│   │   ├── prediction.py
│   │   ├── quant_decision.py
│   │   ├── readiness.py
│   │   ├── realness_guard.py
│   │   ├── revenue_reconciliation.py
│   │   ├── risk_limits.py
│   │   ├── rpc_endpoints.py
│   │   ├── rpc_pool.py
│   │   ├── sent_trades.py
│   │   ├── sepolia.py
│   │   ├── sepolia_collect.py
│   │   ├── swarm_daemon.py
│   │   ├── swarm_runtime.py
│   │   ├── test_bot_swarm.py
│   │   ├── test_broadcast_guard.py
│   │   ├── test_cli.py
│   │   ├── test_config.py
│   │   ├── test_config_validation.py
│   │   ├── test_connectivity.py
│   │   ├── test_db_guard.py
│   │   ├── test_dryrun.py
│   │   ├── test_dryrun_tui.py
│   │   ├── test_edge_reality.py
│   │   ├── test_env_autowire.py
│   │   ├── test_env_wiring.py
│   │   ├── test_executor_funding.py
│   │   ├── test_flash_engine.py
│   │   ├── test_flash_pro.py
│   │   ├── test_fx_engine.py
│   │   ├── test_fx_patterns.py
│   │   ├── test_gelato_relay.py
│   │   ├── test_golive.py
│   │   ├── test_integrate.py
│   │   ├── test_learning_loop.py
│   │   ├── test_mainnet_sim.py
│   │   ├── test_ops.py
│   │   ├── test_paper_account.py
│   │   ├── test_paper_decision.py
│   │   ├── test_platform_detect.py
│   │   ├── test_quant_decision.py
│   │   ├── test_readiness.py
│   │   ├── test_revenue_reconciliation.py
│   │   ├── test_risk_limits.py
│   │   ├── test_rpc_endpoints.py
│   │   ├── test_rpc_pool.py
│   │   ├── test_sent_trades.py
│   │   ├── test_sepolia.py
│   │   ├── test_sepolia_collect.py
│   │   ├── test_swarm_daemon.py
│   │   ├── test_swarm_runtime.py
│   │   ├── test_swarm_wiring.py
│   │   ├── test_testnet_flashloan.py
│   │   ├── test_training_page.py
│   │   ├── test_venues.py
│   │   ├── test_wallet.py
│   │   ├── test_wallet_lanes.py
│   │   ├── test_web3_contract.py
│   │   ├── training_page.py
│   │   ├── triangular_scanner.py
│   │   ├── venues.py
│   │   ├── wallet.py
│   │   └── wallet_lanes.py
│   ├── jdl_native
│   │   ├── .gitignore
│   │   ├── __init__.py
│   │   ├── _ctypes_backend.py
│   │   ├── _jdl.pyx
│   │   ├── _pyfallback.py
│   │   ├── jdl_hotpath.h
│   │   ├── setup.py
│   │   └── test_jdl_native.py
│   ├── conftest.py
│   ├── flash_supervisor.py
│   ├── LICENSE
│   ├── pyproject.toml
│   ├── requirements_flash.txt
│   ├── sitecustomize.py
│   └── test_flash_supervisor.py
├── rust
│   └── hotpath
│       ├── src
│       │   ├── evm
│       │   │   ├── cfg.rs
│       │   │   ├── decompiler.rs
│       │   │   ├── disasm.rs
│       │   │   ├── mod.rs
│       │   │   ├── opcodes.rs
│       │   │   ├── security.rs
│       │   │   ├── signatures.rs
│       │   │   ├── symbolic.rs
│       │   │   └── types.rs
│       │   ├── lib.rs
│       │   ├── main.rs
│       │   └── probe.rs
│       ├── Cargo.lock
│       └── Cargo.toml
├── scripts
│   ├── bootstrap-linux-env.sh
│   ├── golive.sh
│   ├── repo-inventory.py
│   ├── run-all-tests.sh
│   ├── security-audit.sh
│   ├── setup.ps1
│   ├── start-swarm-daemon.sh
│   ├── termux-boot-swarm.sh
│   ├── termux-install.sh
│   ├── termux-verify.sh
│   └── userland-setup.sh
├── .env.template
├── .gitignore
├── index.html
├── LICENSE
├── main.js
├── package.json
├── POLYGLOT.md
├── preload.js
├── README.md
├── README_FLASH.md
├── setup.sh
├── start.sh
├── styles.css
└── TERMUX.md
```

21 directories, 198 files

## File List

```
.env.template
.github/dependabot.yml
.github/workflows/ci.yml
.github/workflows/release.yml
.github/workflows/security.yml
.gitignore
LICENSE
POLYGLOT.md
README.md
README_FLASH.md
TERMUX.md
contracts/.gitignore
contracts/LICENSE
contracts/README.md
contracts/contracts/ArbitrageLib.sol
contracts/contracts/FlashZeroGas.sol
contracts/contracts/NexusFlashReceiver.sol
contracts/contracts/ProfitPaymaster.sol
contracts/contracts/interfaces/IAaveV3Pool.sol
contracts/contracts/interfaces/IBalancerVault.sol
contracts/contracts/interfaces/ICurvePool.sol
contracts/contracts/interfaces/IUniswapV3Router.sol
contracts/contracts/interfaces/IV3StylePool.sol
contracts/contracts/testnet/MockAavePool.sol
contracts/contracts/testnet/MockERC20.sol
contracts/contracts/testnet/MockV3Router.sol
contracts/foundry.toml
contracts/hardhat.config.js
contracts/package-lock.json
contracts/package.json
contracts/scripts/build-deploy-artifact.js
contracts/scripts/deploy-arb-lib.js
contracts/scripts/deploy-flash-receiver.js
contracts/scripts/require-env.js
contracts/test/NexusFlashReceiver.t.sol
contracts/test/NexusFlashReceiverInvariant.t.sol
contracts/test/PoolSwap.t.sol
contracts/test/ProfitPaymaster.t.sol
contracts/test/fork-flash.test.js
contracts/test/testnet-mock-flash.test.js
docs/REPOSITORY_CODEBASE_ANALYSIS.md
docs/SEPOLIA_DRYRUN.md
docs/TERMUX_DEEPDIVE.md
docs/TERMUX_WALKTHROUGH.md
docs/USERLAND.md
index.html
main.js
node/package-lock.json
node/package.json
node/src/chain.js
node/src/hotpath.js
node/src/index.js
node/src/rpc.js
node/test/hotpath.test.js
node/test/rpc_failover.test.js
node/test/scan_validation.test.js
package.json
preload.js
python/LICENSE
python/conftest.py
python/flash_supervisor.py
python/jdl_flash/__init__.py
python/jdl_flash/_paths.py
python/jdl_flash/advanced_math.py
python/jdl_flash/artifacts/MockV3Router.json
python/jdl_flash/artifacts/NexusFlashReceiver.json
python/jdl_flash/bot_swarm.py
python/jdl_flash/broadcast_guard.py
python/jdl_flash/cli.py
python/jdl_flash/config.py
python/jdl_flash/connectivity.py
python/jdl_flash/deploy_gelato.py
python/jdl_flash/deploy_mock_router.py
python/jdl_flash/deploy_receiver.py
python/jdl_flash/dryrun.py
python/jdl_flash/dryrun_tui.py
python/jdl_flash/edge_reality.py
python/jdl_flash/engine_daemon.py
python/jdl_flash/env_autowire.py
python/jdl_flash/flash_loan_engine.py
python/jdl_flash/flash_pro.py
python/jdl_flash/fx_engine.py
python/jdl_flash/fx_patterns.py
python/jdl_flash/gelato_relay.py
python/jdl_flash/golive.py
python/jdl_flash/integrate.py
python/jdl_flash/learning_loop.py
python/jdl_flash/loan_optimizer.py
python/jdl_flash/mainnet_sim.py
python/jdl_flash/market_analysis.py
python/jdl_flash/ops.py
python/jdl_flash/paper_account.py
python/jdl_flash/paper_decision.py
python/jdl_flash/paths.py
python/jdl_flash/pattern_recognition.py
python/jdl_flash/platform_detect.py
python/jdl_flash/prediction.py
python/jdl_flash/quant_decision.py
python/jdl_flash/readiness.py
python/jdl_flash/realness_guard.py
python/jdl_flash/revenue_reconciliation.py
python/jdl_flash/risk_limits.py
python/jdl_flash/rpc_endpoints.py
python/jdl_flash/rpc_pool.py
python/jdl_flash/sent_trades.py
python/jdl_flash/sepolia.py
python/jdl_flash/sepolia_collect.py
python/jdl_flash/swarm_daemon.py
python/jdl_flash/swarm_runtime.py
python/jdl_flash/test_bot_swarm.py
python/jdl_flash/test_broadcast_guard.py
python/jdl_flash/test_cli.py
python/jdl_flash/test_config.py
python/jdl_flash/test_config_validation.py
python/jdl_flash/test_connectivity.py
python/jdl_flash/test_db_guard.py
python/jdl_flash/test_dryrun.py
python/jdl_flash/test_dryrun_tui.py
python/jdl_flash/test_edge_reality.py
python/jdl_flash/test_env_autowire.py
python/jdl_flash/test_env_wiring.py
python/jdl_flash/test_executor_funding.py
python/jdl_flash/test_flash_engine.py
python/jdl_flash/test_flash_pro.py
python/jdl_flash/test_fx_engine.py
python/jdl_flash/test_fx_patterns.py
python/jdl_flash/test_gelato_relay.py
python/jdl_flash/test_golive.py
python/jdl_flash/test_integrate.py
python/jdl_flash/test_learning_loop.py
python/jdl_flash/test_mainnet_sim.py
python/jdl_flash/test_ops.py
python/jdl_flash/test_paper_account.py
python/jdl_flash/test_paper_decision.py
python/jdl_flash/test_platform_detect.py
python/jdl_flash/test_quant_decision.py
python/jdl_flash/test_readiness.py
python/jdl_flash/test_revenue_reconciliation.py
python/jdl_flash/test_risk_limits.py
python/jdl_flash/test_rpc_endpoints.py
python/jdl_flash/test_rpc_pool.py
python/jdl_flash/test_sent_trades.py
python/jdl_flash/test_sepolia.py
python/jdl_flash/test_sepolia_collect.py
python/jdl_flash/test_swarm_daemon.py
python/jdl_flash/test_swarm_runtime.py
python/jdl_flash/test_swarm_wiring.py
python/jdl_flash/test_testnet_flashloan.py
python/jdl_flash/test_training_page.py
python/jdl_flash/test_venues.py
python/jdl_flash/test_wallet.py
python/jdl_flash/test_wallet_lanes.py
python/jdl_flash/test_web3_contract.py
python/jdl_flash/training_page.py
python/jdl_flash/triangular_scanner.py
python/jdl_flash/venues.py
python/jdl_flash/wallet.py
python/jdl_flash/wallet_lanes.py
python/jdl_native/.gitignore
python/jdl_native/__init__.py
python/jdl_native/_ctypes_backend.py
python/jdl_native/_jdl.pyx
python/jdl_native/_pyfallback.py
python/jdl_native/jdl_hotpath.h
python/jdl_native/setup.py
python/jdl_native/test_jdl_native.py
python/pyproject.toml
python/requirements_flash.txt
python/sitecustomize.py
python/test_flash_supervisor.py
rust/hotpath/Cargo.lock
rust/hotpath/Cargo.toml
rust/hotpath/src/evm/cfg.rs
rust/hotpath/src/evm/decompiler.rs
rust/hotpath/src/evm/disasm.rs
rust/hotpath/src/evm/mod.rs
rust/hotpath/src/evm/opcodes.rs
rust/hotpath/src/evm/security.rs
rust/hotpath/src/evm/signatures.rs
rust/hotpath/src/evm/symbolic.rs
rust/hotpath/src/evm/types.rs
rust/hotpath/src/lib.rs
rust/hotpath/src/main.rs
rust/hotpath/src/probe.rs
scripts/bootstrap-linux-env.sh
scripts/golive.sh
scripts/repo-inventory.py
scripts/run-all-tests.sh
scripts/security-audit.sh
scripts/setup.ps1
scripts/start-swarm-daemon.sh
scripts/termux-boot-swarm.sh
scripts/termux-install.sh
scripts/termux-verify.sh
scripts/userland-setup.sh
setup.sh
start.sh
styles.css
```

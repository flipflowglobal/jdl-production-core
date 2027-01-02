// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

// Offline Forge tests for NexusFlashReceiver.initiateLiquidation — the atomic
// flash-loan-funded Aave liquidation path — against MockAavePool (liquidation
// scenario) + MockV3Router (collateral -> debt swap). No fork, no RPC:
//   forge test --match-path test/Liquidation.t.sol -vv
// (on Termux use the cached ARM solc if the pinned 0.8.20 cannot be fetched:
//   forge test --use /data/data/com.termux/files/usr/libexec/foundry/svm/0.8.28/solc-0.8.28)
import {Test} from "forge-std/Test.sol";
import {NexusFlashReceiver} from "../contracts/NexusFlashReceiver.sol";
import {ArbitrageLib} from "../contracts/ArbitrageLib.sol";
import {MockAavePool} from "../contracts/testnet/MockAavePool.sol";
import {MockERC20} from "../contracts/testnet/MockERC20.sol";
import {MockV3Router} from "../contracts/testnet/MockV3Router.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";

contract LiquidationTest is Test {
    uint256 internal constant ONE = 1e6; // both mocks use 6 decimals

    MockERC20 debt;
    MockERC20 collateral;
    MockAavePool pool;
    MockV3Router router;
    NexusFlashReceiver receiver;

    address borrower = address(0xBEEF);
    address stranger = address(0xCAFE);

    uint256 constant DEBT_TO_COVER = 1_000 * ONE;
    uint24 constant FEE = 500;

    function setUp() public {
        debt = new MockERC20("Mock Debt", "mDEBT", 6);
        collateral = new MockERC20("Mock Collateral", "mCOL", 6);
        pool = new MockAavePool();
        router = new MockV3Router();
        receiver = new NexusFlashReceiver(address(this), address(pool), address(router), address(0x1));

        // Flash-loan liquidity (debt) and seizable collateral held by the pool.
        debt.mint(address(this), 1_000_000 * ONE);
        collateral.mint(address(this), 1_000_000 * ONE);
        debt.approve(address(pool), type(uint256).max);
        collateral.approve(address(pool), type(uint256).max);
        pool.fund(address(debt), 500_000 * ONE);
        pool.fund(address(collateral), 100_000 * ONE);

        // Underwater borrower: HF 0.8, 5% liquidation bonus (10500 bps = 1.05x).
        pool.setLiquidationScenario(
            address(collateral), address(debt), borrower, 0.8e18, 10500
        );

        _seedRouter(120_000 * ONE); // 1.20 debt per collateral: profitable unwind
    }

    function _seedRouter(uint256 debtReserve) internal {
        debt.approve(address(router), type(uint256).max);
        collateral.approve(address(router), type(uint256).max);
        router.seedLiquidity(address(collateral), 100_000 * ONE, address(debt), debtReserve, FEE);
    }

    function _steps(uint256 minOut) internal view returns (ArbitrageLib.SwapStep[] memory s) {
        s = new ArbitrageLib.SwapStep[](1);
        s[0] = ArbitrageLib.SwapStep(
            0, address(0), address(collateral), address(debt), FEE, minOut, 0, 0, bytes32(0)
        );
    }

    function test_SupportsLiquidation() public view {
        assertTrue(receiver.supportsLiquidation());
    }

    function test_ProfitableLiquidationSweepsSurplusToOwner() public {
        uint256 ownerBefore = debt.balanceOf(address(this));
        uint256 poolDebtBefore = debt.balanceOf(address(pool));

        receiver.initiateLiquidation(
            address(collateral), address(debt), borrower, DEBT_TO_COVER, 0, _steps(0)
        );

        uint256 gained = debt.balanceOf(address(this)) - ownerBefore;
        assertGt(gained, 0, "owner received no liquidation surplus");
        assertEq(debt.balanceOf(address(receiver)), 0, "debt left in receiver");
        assertEq(collateral.balanceOf(address(receiver)), 0, "collateral left in receiver");
        // Pool kept the repaid debt plus the 5 bps flash premium.
        assertEq(
            debt.balanceOf(address(pool)) - poolDebtBefore,
            DEBT_TO_COVER + DEBT_TO_COVER / 2_000, // 5 bps premium
            "pool did not receive principal + premium"
        );
        assertEq(debt.allowance(address(receiver), address(pool)), 0, "standing allowance left behind");
    }

    function test_HealthyPositionReverts() public {
        pool.setLiquidationScenario(
            address(collateral), address(debt), borrower, 1.2e18, 10500
        );
        vm.expectRevert(
            abi.encodeWithSelector(
                NexusFlashReceiver.PositionHealthy.selector, uint256(1.2e18)
            )
        );
        receiver.initiateLiquidation(
            address(collateral), address(debt), borrower, DEBT_TO_COVER, 0, _steps(0)
        );
    }

    function test_UnprofitableUnwindRevertsAndLosesNothing() public {
        // Re-seed at a loss-making price in a fresh router stack is complex;
        // instead demand an impossible minProfit floor on the unwind.
        uint256 ownerBefore = debt.balanceOf(address(this));
        vm.expectRevert(); // InsufficientProfit(gained, premium + minProfit)
        receiver.initiateLiquidation(
            address(collateral), address(debt), borrower,
            DEBT_TO_COVER, 10_000 * ONE, _steps(0)
        );
        assertEq(debt.balanceOf(address(this)), ownerBefore, "owner lost funds on a reverted liquidation");
        assertEq(debt.balanceOf(address(receiver)), 0, "debt left in receiver after revert");
        assertEq(collateral.balanceOf(address(receiver)), 0, "collateral left in receiver after revert");
    }

    function test_SlippageFloorOnUnwindIsEnforced() public {
        vm.expectRevert(); // receiver SlippageExceeded / router min-out
        receiver.initiateLiquidation(
            address(collateral), address(debt), borrower,
            DEBT_TO_COVER, 0, _steps(2_000 * ONE)
        );
    }

    function test_SelfLiquidationReverts() public {
        vm.expectRevert(NexusFlashReceiver.SelfLiquidation.selector);
        receiver.initiateLiquidation(
            address(collateral), address(debt), address(receiver),
            DEBT_TO_COVER, 0, _steps(0)
        );
    }

    function test_BrokenStepChainReverts() public {
        ArbitrageLib.SwapStep[] memory s = new ArbitrageLib.SwapStep[](1);
        s[0] = ArbitrageLib.SwapStep(
            0, address(0), address(debt), address(debt), FEE, 0, 0, 0, bytes32(0)
        );
        vm.expectRevert(NexusFlashReceiver.InvalidLiquidationSteps.selector);
        receiver.initiateLiquidation(
            address(collateral), address(debt), borrower, DEBT_TO_COVER, 0, s
        );
    }

    function test_InitiateLiquidationOwnerOnly() public {
        vm.prank(stranger);
        vm.expectRevert();
        receiver.initiateLiquidation(
            address(collateral), address(debt), borrower, DEBT_TO_COVER, 0, _steps(0)
        );
    }

    function test_DirectLiquidationCallbackStillRequiresAavePool() public {
        vm.prank(stranger);
        vm.expectRevert(
            abi.encodeWithSelector(
                NexusFlashReceiver.OnlyAavePool.selector, stranger, address(pool)
            )
        );
        receiver.executeOperation(address(debt), 1, 0, address(receiver), "");
    }

    receive() external payable {}
}

// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";

interface IFlashLoanSimpleReceiver {
    function executeOperation(
        address asset,
        uint256 amount,
        uint256 premium,
        address initiator,
        bytes calldata params
    ) external returns (bool);
}

/**
 * @title MockAavePool
 * @notice Local test double for Aave V3's Pool.flashLoanSimple, faithful to the
 * parts NexusFlashReceiver and the Python tooling depend on:
 *   - premium = amount.percentMul(FLASHLOAN_PREMIUM_TOTAL), i.e. rounded half-up
 *     exactly as Aave's PercentageMath does (not floored);
 *   - FLASHLOAN_PREMIUM_TOTAL() getter, so the same on-chain premium read used
 *     against the real Sepolia Pool works against this mock;
 *   - initiator passed to executeOperation is msg.sender (the receiver itself
 *     when it calls flashLoanSimple), and a false return reverts;
 *   - repayment of amount + premium is pulled from the receiver via transferFrom.
 * Used only by contracts/test and local end-to-end validation of the Python
 * scripts — never deployed to a public network; the Sepolia flow uses Aave's
 * real Pool.
 */
contract MockAavePool {
    using SafeERC20 for IERC20;

    uint128 public constant FLASHLOAN_PREMIUM_TOTAL = 5; // bps, Aave V3's current value
    uint256 private constant PERCENTAGE_FACTOR = 1e4;
    uint256 private constant HALF_PERCENTAGE_FACTOR = 0.5e4;

    error InvalidFlashLoanExecutorReturn();
    error InsufficientLiquidity(uint256 available, uint256 requested);
    error LiquidationScenarioMismatch();
    error PositionHealthy(uint256 healthFactor);

    // ─── Liquidation scenario (test-only) ───────────────────────────────────
    // One configured borrower whose debt can be liquidated against collateral
    // held by this mock (fund it with fund(collateral, amount)). The mock
    // assumes a 1:1 oracle price between debt and collateral raw units, so
    // seized = actualDebt * bonusBps / 10000, capped by collateral held —
    // the same shape as Aave's _calculateAvailableCollateralToLiquidate.
    address public liqCollateralAsset;
    address public liqDebtAsset;
    address public liqUser;
    uint256 public liqBonusBps = 10500; // 105% multiplier = 5% bonus
    uint256 public userHealthFactor = type(uint256).max; // healthy until set

    event LiquidationScenarioSet(
        address indexed collateralAsset, address indexed debtAsset,
        address indexed user, uint256 healthFactor, uint256 bonusBps
    );
    event LiquidationExecutedMock(
        address indexed collateralAsset, address indexed debtAsset,
        address indexed user, uint256 actualDebt, uint256 seizedCollateral
    );

    /// @notice Configure the single liquidatable test position.
    function setLiquidationScenario(
        address collateralAsset,
        address debtAsset,
        address user,
        uint256 healthFactor,
        uint256 bonusBps
    ) external {
        liqCollateralAsset = collateralAsset;
        liqDebtAsset = debtAsset;
        liqUser = user;
        userHealthFactor = healthFactor;
        liqBonusBps = bonusBps;
        emit LiquidationScenarioSet(collateralAsset, debtAsset, user, healthFactor, bonusBps);
    }

    /// @notice Minimal getUserAccountData for the configured borrower.
    function getUserAccountData(address user)
        external
        view
        returns (uint256, uint256, uint256, uint256, uint256, uint256)
    {
        if (user == liqUser) {
            return (0, 0, 0, 8000, 7500, userHealthFactor);
        }
        return (0, 0, 0, 0, 0, type(uint256).max);
    }

    /// @notice Mock liquidationCall: pulls the repaid debt from msg.sender and
    ///         transfers seized collateral underlying to msg.sender.
    function liquidationCall(
        address collateralAsset,
        address debtAsset,
        address user,
        uint256 debtToCover,
        address receiveAToken
    ) external payable {
        require(receiveAToken == address(0), "mock: receiveAToken must be 0 (underlying)");
        if (collateralAsset != liqCollateralAsset || debtAsset != liqDebtAsset || user != liqUser) {
            revert LiquidationScenarioMismatch();
        }
        if (userHealthFactor >= 1e18) revert PositionHealthy(userHealthFactor);

        uint256 seized = (debtToCover * liqBonusBps) / PERCENTAGE_FACTOR;
        uint256 available = IERC20(collateralAsset).balanceOf(address(this));
        uint256 actualDebt = debtToCover;
        if (seized > available) {
            seized = available;
            actualDebt = (seized * PERCENTAGE_FACTOR) / liqBonusBps;
        }
        if (actualDebt > 0) IERC20(debtAsset).safeTransferFrom(msg.sender, address(this), actualDebt);
        if (seized > 0) IERC20(collateralAsset).safeTransfer(msg.sender, seized);
        emit LiquidationExecutedMock(collateralAsset, debtAsset, user, actualDebt, seized);
    }

    /// @notice Supplies lendable liquidity to this mock pool.
    function fund(address asset, uint256 amount) external {
        IERC20(asset).safeTransferFrom(msg.sender, address(this), amount);
    }

    function flashLoanSimple(
        address receiverAddress,
        address asset,
        uint256 amount,
        bytes calldata params,
        uint16 /* referralCode */
    ) external {
        uint256 available = IERC20(asset).balanceOf(address(this));
        if (amount > available) revert InsufficientLiquidity(available, amount);

        uint256 premium = (amount * FLASHLOAN_PREMIUM_TOTAL + HALF_PERCENTAGE_FACTOR) / PERCENTAGE_FACTOR;
        IERC20(asset).safeTransfer(receiverAddress, amount);
        if (!IFlashLoanSimpleReceiver(receiverAddress).executeOperation(asset, amount, premium, msg.sender, params)) {
            revert InvalidFlashLoanExecutorReturn();
        }
        IERC20(asset).safeTransferFrom(receiverAddress, address(this), amount + premium);
    }
}

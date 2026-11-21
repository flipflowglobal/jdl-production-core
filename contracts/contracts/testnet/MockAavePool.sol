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

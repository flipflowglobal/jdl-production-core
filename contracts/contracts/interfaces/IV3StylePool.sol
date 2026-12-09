// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

/**
 * @title IV3StylePool
 * @notice The swap entry point shared by Uniswap-V3-style concentrated-liquidity
 *         pools: Uniswap V3, SushiSwap V3 and PancakeSwap V3 (identical ABI), and
 *         Algebra pools such as Camelot V3 (same argument types, so the same
 *         selector 0x128acb08; Algebra names them zeroToOne/amountRequired/
 *         limitSqrtPrice).
 *
 *         The pool sends the output first, then calls back into msg.sender for
 *         payment: uniswapV3SwapCallback (Uniswap, SushiSwap), pancakeV3SwapCallback
 *         (PancakeSwap) or algebraSwapCallback (Algebra), each
 *         (int256 amount0Delta, int256 amount1Delta, bytes data). A positive delta
 *         is what the pool must receive.
 */
interface IV3StylePool {
    function swap(
        address recipient,
        bool zeroForOne,
        int256 amountSpecified,
        uint160 sqrtPriceLimitX96,
        bytes calldata data
    ) external returns (int256 amount0, int256 amount1);
}

// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";
import {SafeERC20} from "@openzeppelin/contracts/token/ERC20/utils/SafeERC20.sol";
import {ReentrancyGuard} from "@openzeppelin/contracts/utils/ReentrancyGuard.sol";

/**
 * @title MockV3Router
 * @notice Testnet-only swap venue for NexusFlashReceiver's Uniswap leg on
 * Arbitrum Sepolia. NexusFlashReceiver calls the ORIGINAL Uniswap V3 SwapRouter
 * ABI, whose ExactInputSingleParams carries a `deadline` field. Arbitrum Sepolia
 * only has SwapRouter02 (0x101F443B4d1b059569D643917553c771E1b9663E), whose
 * exactInputSingle struct has no `deadline` — a different function selector,
 * so the receiver's call reverts against it. This contract implements the exact
 * selector the receiver calls, backed by owner-seeded constant-product pools
 * keyed by (tokenIn, tokenOut, fee), so the receiver's real borrow -> swap ->
 * swap -> repay path can execute on Sepolia.
 *
 * Pool accounting: one pool per unordered token pair and fee. Each pool is
 * stored from both directions — reserveIn[A][B][fee] == reserveOut[B][A][fee]
 * is A's side of the pool — and every state change updates both views, so a
 * swap in either direction sees the same pool.
 *
 * sqrtPriceLimitX96 is accepted for ABI compatibility and ignored (the receiver
 * always passes 0). Not for mainnet use.
 */
contract MockV3Router is ReentrancyGuard {
    using SafeERC20 for IERC20;

    uint24 private constant FEE_DENOMINATOR = 1_000_000;

    address public immutable owner;

    mapping(address => mapping(address => mapping(uint24 => uint256))) public reserveIn;
    mapping(address => mapping(address => mapping(uint24 => uint256))) public reserveOut;

    struct ExactInputSingleParams {
        address tokenIn;
        address tokenOut;
        uint24 fee;
        address recipient;
        uint256 deadline;
        uint256 amountIn;
        uint256 amountOutMinimum;
        uint160 sqrtPriceLimitX96;
    }

    event Seeded(address indexed tokenA, address indexed tokenB, uint24 fee, uint256 amountA, uint256 amountB);
    event Swapped(
        address indexed tokenIn,
        address indexed tokenOut,
        uint24 fee,
        uint256 amountIn,
        uint256 amountOut,
        address recipient
    );
    event LiquidityWithdrawn(
        address indexed tokenA,
        address indexed tokenB,
        uint24 fee,
        uint256 amountA,
        uint256 amountB,
        address to
    );

    error NotOwner();
    error Expired();
    error NoLiquidity();
    error SlippageTooHigh(uint256 amountOut, uint256 amountOutMinimum);
    error InvalidFee(uint24 fee);
    error InvalidPair();
    error ZeroAmount();
    error ZeroAddress();

    constructor() {
        owner = msg.sender;
    }

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    /// @notice Adds liquidity to the (tokenA, tokenB, fee) pool. The caller must
    /// have approved this contract for both amounts. Seeding an existing pool adds
    /// to it, so a pool's price only moves if the new amounts are off-ratio.
    function seedLiquidity(
        address tokenA,
        uint256 amountA,
        address tokenB,
        uint256 amountB,
        uint24 fee
    ) external onlyOwner nonReentrant {
        if (tokenA == address(0) || tokenB == address(0)) revert ZeroAddress();
        if (tokenA == tokenB) revert InvalidPair();
        if (fee == 0 || fee >= FEE_DENOMINATOR) revert InvalidFee(fee);
        if (amountA == 0 || amountB == 0) revert ZeroAmount();

        reserveIn[tokenA][tokenB][fee] += amountA;
        reserveOut[tokenA][tokenB][fee] += amountB;
        reserveIn[tokenB][tokenA][fee] += amountB;
        reserveOut[tokenB][tokenA][fee] += amountA;
        emit Seeded(tokenA, tokenB, fee, amountA, amountB);

        IERC20(tokenA).safeTransferFrom(msg.sender, address(this), amountA);
        IERC20(tokenB).safeTransferFrom(msg.sender, address(this), amountB);
    }

    /// @notice Removes the entire (tokenA, tokenB, fee) pool and sends both sides
    /// to `to`. Lets the owner recover seeded test tokens — including from a pool
    /// left behind by a partially completed seeding run.
    function withdrawLiquidity(
        address tokenA,
        address tokenB,
        uint24 fee,
        address to
    ) external onlyOwner nonReentrant returns (uint256 amountA, uint256 amountB) {
        if (to == address(0)) revert ZeroAddress();
        amountA = reserveIn[tokenA][tokenB][fee];
        amountB = reserveOut[tokenA][tokenB][fee];
        if (amountA == 0 && amountB == 0) revert NoLiquidity();

        reserveIn[tokenA][tokenB][fee] = 0;
        reserveOut[tokenA][tokenB][fee] = 0;
        reserveIn[tokenB][tokenA][fee] = 0;
        reserveOut[tokenB][tokenA][fee] = 0;
        emit LiquidityWithdrawn(tokenA, tokenB, fee, amountA, amountB, to);

        if (amountA > 0) IERC20(tokenA).safeTransfer(to, amountA);
        if (amountB > 0) IERC20(tokenB).safeTransfer(to, amountB);
    }

    /// @notice Exact output exactInputSingle would return for `amountIn` against
    /// the current pool state. Same arithmetic as the swap itself.
    function quoteExactInputSingle(
        address tokenIn,
        address tokenOut,
        uint24 fee,
        uint256 amountIn
    ) external view returns (uint256 amountOut) {
        return _amountOut(
            reserveIn[tokenIn][tokenOut][fee],
            reserveOut[tokenIn][tokenOut][fee],
            fee,
            amountIn
        );
    }

    /// @notice Matches IUniswapV3Router.exactInputSingle (contracts/interfaces/IUniswapV3Router.sol).
    function exactInputSingle(ExactInputSingleParams calldata params)
        external
        nonReentrant
        returns (uint256 amountOut)
    {
        if (block.timestamp > params.deadline) revert Expired();
        if (params.amountIn == 0) revert ZeroAmount();
        if (params.recipient == address(0)) revert ZeroAddress();

        amountOut = _amountOut(
            reserveIn[params.tokenIn][params.tokenOut][params.fee],
            reserveOut[params.tokenIn][params.tokenOut][params.fee],
            params.fee,
            params.amountIn
        );
        if (amountOut < params.amountOutMinimum) revert SlippageTooHigh(amountOut, params.amountOutMinimum);

        reserveIn[params.tokenIn][params.tokenOut][params.fee] += params.amountIn;
        reserveOut[params.tokenIn][params.tokenOut][params.fee] -= amountOut;
        reserveIn[params.tokenOut][params.tokenIn][params.fee] -= amountOut;
        reserveOut[params.tokenOut][params.tokenIn][params.fee] += params.amountIn;
        emit Swapped(params.tokenIn, params.tokenOut, params.fee, params.amountIn, amountOut, params.recipient);

        IERC20(params.tokenIn).safeTransferFrom(msg.sender, address(this), params.amountIn);
        IERC20(params.tokenOut).safeTransfer(params.recipient, amountOut);
    }

    /// @dev Constant product with the fee (hundredths of a bip, Uniswap's units:
    /// 500 = 0.05%) taken off amountIn. amountOut < rOut always holds for rIn > 0,
    /// so a swap can never drain a pool side to zero.
    function _amountOut(uint256 rIn, uint256 rOut, uint24 fee, uint256 amountIn)
        private
        pure
        returns (uint256)
    {
        if (rIn == 0 || rOut == 0) revert NoLiquidity();
        if (fee >= FEE_DENOMINATOR) revert InvalidFee(fee);
        uint256 amountInAfterFee = (amountIn * (FEE_DENOMINATOR - fee)) / FEE_DENOMINATOR;
        return (rOut * amountInAfterFee) / (rIn + amountInAfterFee);
    }
}

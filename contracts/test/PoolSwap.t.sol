// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

// Foundry mainnet-fork tests for protocol 3 — direct swaps on Uniswap-V3-style
// pools (Uniswap V3, SushiSwap V3, PancakeSwap V3, Camelot/Algebra) — through
// real Aave flash loans and real pools on an Arbitrum One fork.
//
// A profitable route is made real, not mocked: the test first dumps WETH into
// one pool (as a large trader would), leaving WETH cheap there, then flash-loans
// USDC to buy WETH on that pool and sell it on Uniswap's deep 0.05% pool.
//
// Run:  ARB_RPC_URL=https://arb1.arbitrum.io/rpc forge test --match-path test/PoolSwap.t.sol -vv
import {Test} from "forge-std/Test.sol";
import {NexusFlashReceiver} from "../contracts/NexusFlashReceiver.sol";
import {ArbitrageLib} from "../contracts/ArbitrageLib.sol";
import {IV3StylePool} from "../contracts/interfaces/IV3StylePool.sol";
import {IERC20} from "@openzeppelin/contracts/token/ERC20/IERC20.sol";

interface IPoolTokens {
    function token0() external view returns (address);
    function token1() external view returns (address);
}

/// A pool that asks the receiver for more than the swap's input.
contract OverchargingPool {
    function swap(address, bool, int256 amountSpecified, uint160, bytes calldata)
        external returns (int256, int256)
    {
        NexusFlashReceiver(payable(msg.sender)).uniswapV3SwapCallback(amountSpecified + 1, 0, "");
        return (0, 0);
    }
}

/// A pool that tries to be paid twice for one swap.
contract DoubleChargingPool {
    function swap(address, bool, int256 amountSpecified, uint160, bytes calldata)
        external returns (int256, int256)
    {
        NexusFlashReceiver(payable(msg.sender)).uniswapV3SwapCallback(amountSpecified / 2, 0, "");
        NexusFlashReceiver(payable(msg.sender)).uniswapV3SwapCallback(amountSpecified / 2, 0, "");
        return (0, 0);
    }
}

contract PoolSwapForkTest is Test {
    address constant AAVE_V3_POOL   = 0x794a61358D6845594F94dc1DB02A252b5b4814aD;
    address constant UNI_V3_ROUTER  = 0xE592427A0AEce92De3Edee1F18E0157C05861564;
    address constant BALANCER_VAULT = 0xBA12222222228d8Ba445958a75a0704d566BF2C8;
    address constant USDC           = 0xaf88d065e77c8cC2239327C5EDb3A432268e5831; // 6dp
    address constant WETH           = 0x82aF49447D8a07e3bd95BD0d56f35241523fBab1; // 18dp

    // Native USDC / WETH pools.
    address constant UNI_500   = 0xC6962004f452bE9203591991D15f6b388e09E8D0;
    address constant UNI_3000  = 0xc473e2aEE3441BF9240Be85eb122aBB059A3B57c;
    address constant SUSHI_500 = 0xf3Eb87C1F6020982173C908E7eB31aA66c1f0296;
    address constant CAKE_500  = 0xd9e2a1a61B6E61b275cEc326465d417e52C1b95c;
    address constant CAMELOT   = 0xB1026b8e7276e7AC75410F1fcbbe21796e8f7526;

    uint160 constant MIN_SQRT_PRICE_LIMIT = 4295128739 + 1;

    NexusFlashReceiver receiver;
    address other = address(0xBEEF);

    function setUp() public {
        string memory rpc = vm.envOr("ARB_RPC_URL", string("https://arb1.arbitrum.io/rpc"));
        vm.createSelectFork(rpc);
        receiver = new NexusFlashReceiver(address(this), AAVE_V3_POOL, UNI_V3_ROUTER, BALANCER_VAULT);
    }

    // ─── helpers ──────────────────────────────────────────────────────────

    function _poolStep(address pool, address tokenIn, address tokenOut)
        internal pure returns (ArbitrageLib.SwapStep memory)
    {
        return ArbitrageLib.SwapStep(3, pool, tokenIn, tokenOut, 0, 0, 0, 0, bytes32(0));
    }

    /// USDC -> WETH on `buyPool`, WETH -> USDC on `sellPool`, both direct.
    function _route(address buyPool, address sellPool) internal pure returns (bytes memory) {
        ArbitrageLib.SwapStep[] memory s = new ArbitrageLib.SwapStep[](2);
        s[0] = _poolStep(buyPool, USDC, WETH);
        s[1] = _poolStep(sellPool, WETH, USDC);
        return abi.encode(s);
    }

    /// Sell `wethIn` WETH into `pool` from this test contract, making WETH cheap there.
    function _dumpWeth(address pool, uint256 wethIn) internal {
        deal(WETH, address(this), wethIn);
        bool zeroForOne = WETH < USDC;   // WETH is token0 on these pools
        assertTrue(zeroForOne, "expected WETH to be token0");
        IV3StylePool(pool).swap(address(this), true, int256(wethIn), MIN_SQRT_PRICE_LIMIT, "");
    }

    // Payment callbacks for _dumpWeth's own swaps.
    function _payPool(int256 a0, int256 a1) internal {
        if (a0 > 0) IERC20(IPoolTokens(msg.sender).token0()).transfer(msg.sender, uint256(a0));
        if (a1 > 0) IERC20(IPoolTokens(msg.sender).token1()).transfer(msg.sender, uint256(a1));
    }
    function uniswapV3SwapCallback(int256 a0, int256 a1, bytes calldata) external { _payPool(a0, a1); }
    function pancakeV3SwapCallback(int256 a0, int256 a1, bytes calldata) external { _payPool(a0, a1); }
    function algebraSwapCallback(int256 a0, int256 a1, bytes calldata) external { _payPool(a0, a1); }

    /// Dislocate `buyPool`, flash-loan `loan` USDC through it and back out on Uniswap
    /// 0.05%, and check the profit reached the owner and nothing was left behind.
    function _assertProfitableRoute(address buyPool, uint256 wethDump, uint256 loan) internal {
        _dumpWeth(buyPool, wethDump);
        uint256 before = IERC20(USDC).balanceOf(address(this));
        receiver.initiateFlashLoan(USDC, loan, _route(buyPool, UNI_500));
        uint256 gained = IERC20(USDC).balanceOf(address(this)) - before;
        assertGt(gained, 0, "owner received no profit");
        assertEq(IERC20(USDC).balanceOf(address(receiver)), 0, "USDC left in receiver");
        assertEq(IERC20(WETH).balanceOf(address(receiver)), 0, "WETH left in receiver");
        // The pool's payment slot was cleared: a late callback from it is refused.
        vm.prank(buyPool);
        vm.expectRevert(abi.encodeWithSelector(NexusFlashReceiver.UnexpectedSwapCallback.selector, buyPool));
        receiver.uniswapV3SwapCallback(1, 0, "");
    }

    /// Run initiateFlashLoan and return its revert data (asserting it reverted).
    /// Aave bubbles the receiver's revert unchanged, so the error can be checked
    /// exactly — a bare expectRevert would also pass on an unrelated failure.
    function _revertData(uint256 loan, bytes memory steps) internal returns (bytes memory err) {
        bool ok;
        (ok, err) = address(receiver).call(
            abi.encodeCall(NexusFlashReceiver.initiateFlashLoan, (USDC, loan, steps)));
        assertFalse(ok, "expected the flash loan to revert");
    }

    // ─── capability + callback guard ─────────────────────────────────────

    function test_SupportsPoolSwaps() public view {
        assertTrue(receiver.supportsPoolSwaps());
    }

    function test_CallbacksRefuseStrangers() public {
        vm.startPrank(other);
        vm.expectRevert(abi.encodeWithSelector(NexusFlashReceiver.UnexpectedSwapCallback.selector, other));
        receiver.uniswapV3SwapCallback(1, 0, "");
        vm.expectRevert(abi.encodeWithSelector(NexusFlashReceiver.UnexpectedSwapCallback.selector, other));
        receiver.pancakeV3SwapCallback(0, 1, "");
        vm.expectRevert(abi.encodeWithSelector(NexusFlashReceiver.UnexpectedSwapCallback.selector, other));
        receiver.algebraSwapCallback(1, 0, "");
        vm.stopPrank();
    }

    function test_CallbacksRefuseARealPoolOutsideASwap() public {
        deal(USDC, address(receiver), 1_000e6);   // something worth stealing
        vm.prank(UNI_500);
        vm.expectRevert(abi.encodeWithSelector(NexusFlashReceiver.UnexpectedSwapCallback.selector, UNI_500));
        receiver.uniswapV3SwapCallback(0, 1_000e6, "");
        assertEq(IERC20(USDC).balanceOf(address(receiver)), 1_000e6);
    }

    function test_PoolCannotTakeMoreThanTheInput() public {
        OverchargingPool bad = new OverchargingPool();
        ArbitrageLib.SwapStep[] memory s = new ArbitrageLib.SwapStep[](1);
        s[0] = _poolStep(address(bad), USDC, WETH);
        assertEq(_revertData(100e6, abi.encode(s)),
                 abi.encodeWithSelector(NexusFlashReceiver.SwapCallbackOverpay.selector, 100e6 + 1, 100e6));
    }

    function test_PoolCannotBePaidTwice() public {
        DoubleChargingPool bad = new DoubleChargingPool();
        ArbitrageLib.SwapStep[] memory s = new ArbitrageLib.SwapStep[](1);
        s[0] = _poolStep(address(bad), USDC, WETH);
        assertEq(_revertData(100e6, abi.encode(s)),
                 abi.encodeWithSelector(NexusFlashReceiver.UnexpectedSwapCallback.selector, address(bad)));
    }

    // ─── real routes ──────────────────────────────────────────────────────

    function test_UnprofitableCrossPoolRouteReverts() public {
        // InsufficientProfit — only gas is lost.
        bytes memory err = _revertData(100e6, _route(UNI_500, SUSHI_500));
        assertEq(bytes4(err), NexusFlashReceiver.InsufficientProfit.selector);
    }

    function test_ProfitableRoute_SushiSwapV3() public {
        _assertProfitableRoute(SUSHI_500, 20 ether, 1_000e6);
    }

    function test_ProfitableRoute_PancakeSwapV3() public {
        _assertProfitableRoute(CAKE_500, 20 ether, 1_000e6);
    }

    function test_ProfitableRoute_CamelotAlgebra() public {
        _assertProfitableRoute(CAMELOT, 3 ether, 500e6);
    }

    function test_ProfitableRoute_UniswapV3Pools() public {
        _assertProfitableRoute(UNI_3000, 30 ether, 1_000e6);
    }

    function test_DirectAndRouterLegsCombine() public {
        _dumpWeth(SUSHI_500, 20 ether);
        ArbitrageLib.SwapStep[] memory s = new ArbitrageLib.SwapStep[](2);
        s[0] = _poolStep(SUSHI_500, USDC, WETH);                                          // protocol 3
        s[1] = ArbitrageLib.SwapStep(0, address(0), WETH, USDC, 500, 0, 0, 0, bytes32(0)); // protocol 0
        uint256 before = IERC20(USDC).balanceOf(address(this));
        receiver.initiateFlashLoan(USDC, 1_000e6, abi.encode(s));
        assertGt(IERC20(USDC).balanceOf(address(this)), before, "no profit");
    }
}

// Offline suite for the Sepolia-testnet mock stack (MockAavePool + MockV3Router)
// and NexusFlashReceiver's profitable path. The mainnet-fork suite proves the
// receiver safely REVERTS on an unprofitable real-market round trip; this one
// proves the receiver actually SUCCEEDS — borrow -> swap -> swap -> repay ->
// profit swept to owner — when a genuine price gap exists, plus every behavior
// of the mock router the Python tooling (deploy_mock_router.py,
// test_testnet_flashloan.py) relies on.
//
// Explicitly resets the Hardhat Network to a plain, unforked chain first, so
// this suite needs no network access and touches no real funds even when it
// runs after test/fork-flash.test.js in a combined run with ARB_RPC_URL set.
//
// Run: npm run test:unit   (gating in CI and scripts/run-all-tests.sh)
const { expect } = require("chai");
const { ethers, network } = require("hardhat");
const { loadFixture } = require("@nomicfoundation/hardhat-network-helpers");

const SWAPSTEP = "tuple(uint8,address,address,address,uint24,uint256,uint8,uint8,bytes32)[]";
const USDC_1 = 1_000_000n; // 1 USDC, 6dp
const WETH_1 = 10n ** 18n; // 1 WETH, 18dp
const BUY_FEE = 500;
const SELL_FEE = 3000;

function encodeSteps(steps) {
  return ethers.AbiCoder.defaultAbiCoder().encode([SWAPSTEP], [steps]);
}

// Mirrors MockV3Router._amountOut exactly (integer arithmetic).
function amountOut(rIn, rOut, fee, amountIn) {
  const inAfterFee = (amountIn * (1_000_000n - BigInt(fee))) / 1_000_000n;
  return (rOut * inAfterFee) / (rIn + inAfterFee);
}

// Aave V3 PercentageMath.percentMul (round half up).
function aavePremium(amount, bps) {
  return (amount * bps + 5_000n) / 10_000n;
}

async function farFuture() {
  const block = await ethers.provider.getBlock("latest");
  return BigInt(block.timestamp) + 3600n;
}

async function deployStack() {
  const [owner, stranger] = await ethers.getSigners();

  const ERC20 = await ethers.getContractFactory("MockERC20");
  const usdc = await ERC20.deploy("Mock USDC", "mUSDC", 6);
  const weth = await ERC20.deploy("Mock WETH", "mWETH", 18);
  const router = await (await ethers.getContractFactory("MockV3Router")).deploy();
  const pool = await (await ethers.getContractFactory("MockAavePool")).deploy();
  const receiver = await (await ethers.getContractFactory("NexusFlashReceiver")).deploy(
    owner.address,
    await pool.getAddress(),
    await router.getAddress(),
    owner.address // Balancer vault slot: unused on this path, constructor only requires non-zero
  );

  const U = await usdc.getAddress();
  const W = await weth.getAddress();
  const R = await router.getAddress();
  const P = await pool.getAddress();

  await usdc.mint(owner.address, 10_000_000n * USDC_1);
  await weth.mint(owner.address, 5_000n * WETH_1);
  await usdc.approve(P, ethers.MaxUint256);
  await pool.fund(U, 500_000n * USDC_1);
  await usdc.approve(R, ethers.MaxUint256);
  await weth.approve(R, ethers.MaxUint256);

  // Deliberate price gap across two fee tiers: buy WETH at ~3,000 USDC on the
  // 0.05% pool, sell it at ~3,300 USDC on the 0.30% pool.
  await router.seedLiquidity(U, 3_000_000n * USDC_1, W, 1_000n * WETH_1, BUY_FEE);
  await router.seedLiquidity(W, 1_000n * WETH_1, U, 3_300_000n * USDC_1, SELL_FEE);

  return { owner, stranger, usdc, weth, router, pool, receiver, U, W, R };
}

describe("NexusFlashReceiver + MockV3Router — offline testnet stack", function () {
  before(async function () {
    await network.provider.request({ method: "hardhat_reset", params: [{}] });
  });

  describe("receiver end to end", function () {
    it("a profitable round trip completes, repays Aave, and sweeps exactly the quoted profit to the owner", async function () {
      const { owner, usdc, router, pool, receiver, U, W } = await loadFixture(deployStack);
      const loan = 100_000n * USDC_1;

      const wethOut = await router.quoteExactInputSingle(U, W, BUY_FEE, loan);
      const usdcBack = await router.quoteExactInputSingle(W, U, SELL_FEE, wethOut);
      const premium = aavePremium(loan, await pool.FLASHLOAN_PREMIUM_TOTAL());
      const expectedProfit = usdcBack - loan - premium;
      expect(expectedProfit).to.be.greaterThan(0n);

      const steps = encodeSteps([
        [0, ethers.ZeroAddress, U, W, BUY_FEE, wethOut, 0, 0, ethers.ZeroHash],
        [0, ethers.ZeroAddress, W, U, SELL_FEE, usdcBack, 0, 0, ethers.ZeroHash],
      ]);
      const before = await usdc.balanceOf(owner.address);
      const poolBefore = await usdc.balanceOf(await pool.getAddress());

      await expect(receiver.initiateFlashLoan(U, loan, steps))
        .to.emit(receiver, "ArbitrageExecuted")
        .withArgs(U, loan, premium, expectedProfit, (v) => v > 0n, 2n);

      expect((await usdc.balanceOf(owner.address)) - before).to.equal(expectedProfit);
      expect((await usdc.balanceOf(await pool.getAddress())) - poolBefore).to.equal(premium);
      expect(await usdc.balanceOf(await receiver.getAddress())).to.equal(0n);
    });

    it("reverts with InsufficientProfit (no funds move) when both legs trade at the same price", async function () {
      const { owner, usdc, router, receiver, U, W } = await loadFixture(deployStack);
      // Round trip through the SAME pool: pays the fee twice, can never profit.
      const loan = 10_000n * USDC_1;
      const steps = encodeSteps([
        [0, ethers.ZeroAddress, U, W, BUY_FEE, 0n, 0, 0, ethers.ZeroHash],
        [0, ethers.ZeroAddress, W, U, BUY_FEE, 0n, 0, 0, ethers.ZeroHash],
      ]);
      const before = await usdc.balanceOf(owner.address);
      await expect(receiver.initiateFlashLoan(U, loan, steps)).to.be.revertedWithCustomError(
        receiver,
        "InsufficientProfit"
      );
      expect(await usdc.balanceOf(owner.address)).to.equal(before);
      expect(await router.reserveIn(U, W, BUY_FEE)).to.equal(3_000_000n * USDC_1);
    });

    it("a per-step minAmountOut above the achievable output reverts the whole flash loan", async function () {
      const { router, receiver, U, W } = await loadFixture(deployStack);
      const loan = 10_000n * USDC_1;
      const wethOut = await router.quoteExactInputSingle(U, W, BUY_FEE, loan);
      const steps = encodeSteps([
        [0, ethers.ZeroAddress, U, W, BUY_FEE, wethOut + 1n, 0, 0, ethers.ZeroHash],
        [0, ethers.ZeroAddress, W, U, SELL_FEE, 0n, 0, 0, ethers.ZeroHash],
      ]);
      // The router enforces amountOutMinimum first; its error bubbles up unchanged
      // through the receiver and the Aave pool.
      await expect(receiver.initiateFlashLoan(U, loan, steps))
        .to.be.revertedWithCustomError(router, "SlippageTooHigh")
        .withArgs(wethOut, wethOut + 1n);
    });
  });

  describe("MockV3Router", function () {
    it("quoteExactInputSingle equals the amount exactInputSingle actually delivers, and matches the reference math", async function () {
      const { owner, weth, router, U, W } = await loadFixture(deployStack);
      const amountIn = 25_000n * USDC_1;
      const rIn = await router.reserveIn(U, W, BUY_FEE);
      const rOut = await router.reserveOut(U, W, BUY_FEE);
      const quoted = await router.quoteExactInputSingle(U, W, BUY_FEE, amountIn);
      expect(quoted).to.equal(amountOut(rIn, rOut, BUY_FEE, amountIn));

      const before = await weth.balanceOf(owner.address);
      await router.exactInputSingle({
        tokenIn: U, tokenOut: W, fee: BUY_FEE, recipient: owner.address,
        deadline: await farFuture(), amountIn, amountOutMinimum: quoted, sqrtPriceLimitX96: 0,
      });
      expect((await weth.balanceOf(owner.address)) - before).to.equal(quoted);

      // Both views of the pool moved consistently.
      expect(await router.reserveIn(U, W, BUY_FEE)).to.equal(rIn + amountIn);
      expect(await router.reserveOut(U, W, BUY_FEE)).to.equal(rOut - quoted);
      expect(await router.reserveIn(W, U, BUY_FEE)).to.equal(rOut - quoted);
      expect(await router.reserveOut(W, U, BUY_FEE)).to.equal(rIn + amountIn);
    });

    it("enforces amountOutMinimum and deadline", async function () {
      const { owner, router, U, W } = await loadFixture(deployStack);
      const amountIn = 1_000n * USDC_1;
      const quoted = await router.quoteExactInputSingle(U, W, BUY_FEE, amountIn);
      const base = { tokenIn: U, tokenOut: W, fee: BUY_FEE, recipient: owner.address, amountIn, sqrtPriceLimitX96: 0 };

      await expect(router.exactInputSingle({ ...base, deadline: await farFuture(), amountOutMinimum: quoted + 1n }))
        .to.be.revertedWithCustomError(router, "SlippageTooHigh")
        .withArgs(quoted, quoted + 1n);

      const block = await ethers.provider.getBlock("latest");
      await expect(
        router.exactInputSingle({ ...base, deadline: BigInt(block.timestamp) - 1n, amountOutMinimum: 0n })
      ).to.be.revertedWithCustomError(router, "Expired");
    });

    it("rejects swaps and quotes against an unseeded pool", async function () {
      const { owner, router, U, W } = await loadFixture(deployStack);
      await expect(router.quoteExactInputSingle(U, W, 10_000, 1n)).to.be.revertedWithCustomError(router, "NoLiquidity");
      await expect(
        router.exactInputSingle({
          tokenIn: U, tokenOut: W, fee: 10_000, recipient: owner.address,
          deadline: await farFuture(), amountIn: 1n, amountOutMinimum: 0n, sqrtPriceLimitX96: 0,
        })
      ).to.be.revertedWithCustomError(router, "NoLiquidity");
    });

    it("validates seedLiquidity inputs and restricts it to the owner", async function () {
      const { stranger, router, U, W } = await loadFixture(deployStack);
      await expect(router.connect(stranger).seedLiquidity(U, 1n, W, 1n, BUY_FEE)).to.be.revertedWithCustomError(router, "NotOwner");
      await expect(router.seedLiquidity(U, 1n, U, 1n, BUY_FEE)).to.be.revertedWithCustomError(router, "InvalidPair");
      await expect(router.seedLiquidity(U, 1n, W, 1n, 0)).to.be.revertedWithCustomError(router, "InvalidFee");
      await expect(router.seedLiquidity(U, 1n, W, 1n, 1_000_000)).to.be.revertedWithCustomError(router, "InvalidFee");
      await expect(router.seedLiquidity(U, 0n, W, 1n, BUY_FEE)).to.be.revertedWithCustomError(router, "ZeroAmount");
      await expect(router.seedLiquidity(ethers.ZeroAddress, 1n, W, 1n, BUY_FEE)).to.be.revertedWithCustomError(router, "ZeroAddress");
    });

    it("withdrawLiquidity returns the full pool to the owner, zeroes both views, and is owner-only", async function () {
      const { owner, stranger, usdc, weth, router, U, W } = await loadFixture(deployStack);
      await expect(router.connect(stranger).withdrawLiquidity(U, W, BUY_FEE, stranger.address))
        .to.be.revertedWithCustomError(router, "NotOwner");

      const usdcBefore = await usdc.balanceOf(owner.address);
      const wethBefore = await weth.balanceOf(owner.address);
      await expect(router.withdrawLiquidity(U, W, BUY_FEE, owner.address))
        .to.emit(router, "LiquidityWithdrawn")
        .withArgs(U, W, BUY_FEE, 3_000_000n * USDC_1, 1_000n * WETH_1, owner.address);

      expect((await usdc.balanceOf(owner.address)) - usdcBefore).to.equal(3_000_000n * USDC_1);
      expect((await weth.balanceOf(owner.address)) - wethBefore).to.equal(1_000n * WETH_1);
      for (const [a, b] of [[U, W], [W, U]]) {
        expect(await router.reserveIn(a, b, BUY_FEE)).to.equal(0n);
        expect(await router.reserveOut(a, b, BUY_FEE)).to.equal(0n);
      }
      // The other fee tier is untouched.
      expect(await router.reserveIn(W, U, SELL_FEE)).to.equal(1_000n * WETH_1);
      await expect(router.withdrawLiquidity(U, W, BUY_FEE, owner.address)).to.be.revertedWithCustomError(router, "NoLiquidity");
    });
  });

  describe("MockAavePool", function () {
    it("charges Aave's percentMul premium (rounded half up) and exposes FLASHLOAN_PREMIUM_TOTAL", async function () {
      const { receiver, pool, U, W } = await loadFixture(deployStack);
      expect(await pool.FLASHLOAN_PREMIUM_TOTAL()).to.equal(5n);
      // 1,000 base units * 5 bps = 0.5 -> Aave rounds half up to 1; a floor would charge 0.
      const loan = 1_000n;
      const steps = encodeSteps([
        [0, ethers.ZeroAddress, U, W, BUY_FEE, 0n, 0, 0, ethers.ZeroHash],
        [0, ethers.ZeroAddress, W, U, SELL_FEE, 0n, 0, 0, ethers.ZeroHash],
      ]);
      await expect(receiver.initiateFlashLoan(U, loan, steps))
        .to.emit(receiver, "ArbitrageExecuted")
        .withArgs(U, loan, aavePremium(loan, 5n), (v) => v > 0n, (v) => v > 0n, 2n);
      expect(aavePremium(loan, 5n)).to.equal(1n);
    });

    it("refuses a loan larger than its liquidity", async function () {
      const { owner, pool, U } = await loadFixture(deployStack);
      await expect(pool.flashLoanSimple(owner.address, U, 500_001n * USDC_1, "0x", 0))
        .to.be.revertedWithCustomError(pool, "InsufficientLiquidity");
    });
  });
});

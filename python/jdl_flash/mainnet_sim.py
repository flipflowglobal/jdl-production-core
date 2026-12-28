"""
mainnet_sim.py — execute a dry-run trade on live Arbitrum One state, unsent.

A quoter answers "what would these swaps return"; it does not borrow from Aave,
pay the premium, run the receiver, or cost gas. This module runs the whole
transaction instead: `eth_simulateV1` executes, on a real node and on top of
the newest mainnet block, the same calldata the live engine would sign, through
the same NexusFlashReceiver bytecode, against the real Aave pool and the real
DEX pools. Nothing is signed and nothing is broadcast.

One request carries these transactions, in order:

  1. deploy NexusFlashReceiver (skipped when the operator's own mainnet
     receiver can take the route — then that contract is executed instead);
  2. read the WETH/USDC pool price, to value gas in USD at the same block;
  3. initiateFlashLoan with the live calldata, MIN_PROFIT_USD floor included;
  4. the same loan without the MIN_PROFIT_USD floor. It is read only when (3)
     reverted, and shows what a trade below the floor would have settled at.

Profit and gas are then read by `flash_loan_engine.realized_outcome`, the same
function that books a live trade from its receipt.

What "exact" means
------------------
The numbers are those of the transaction executing directly on top of
`block`. A real broadcast lands a moment later; if someone else trades the same
pools first, its result differs. No simulation can know that ordering.

Two details matter for matching mined receipts (checked by replaying mined
transactions at their parent block):
  * eth_simulateV1 advances the clock 12 s per block. Arbitrum blocks are
    ~0.25 s apart, so the parent's timestamp is pinned.
  * the base fee and gasPrice must be set, or Nitro leaves its L1 data fee out
    of gasUsed. The L1 part depends on the signed bytes, which do not exist
    here, so gas can differ from a receipt by a few units.
Uniswap-style pools also store a price observation on the first swap of a new
second (about 5,000 gas per pool), so a trade landing in a later second than
`block_time` can use slightly more gas than reported.

A losing flash loan cannot settle: the receiver reverts and the loan is undone.
Its real cost is the gas of the reverted transaction, which is what a REVERTED
result reports as net — and the live engine's pre-flight check would not send
it. `shortfall_usd` is how much the swaps missed repayment by, read from the
receiver's own revert data.
"""
from __future__ import annotations

import json
import logging
from typing import Any, Callable, Dict, List, Optional, Sequence

logger = logging.getLogger(__name__)

SETTLED = "SETTLED"
REVERTED = "REVERTED"
UNAVAILABLE = "UNAVAILABLE"

# Sender of the simulated deployment. It has no key and has never sent a
# transaction (its nonce is pinned to 0), so the receiver address is constant.
_DEPLOYER = "0x00000000000000000000000000000000006a646c"
# Stands in for the owner when WALLET_ADDRESS is not configured.
_PLACEHOLDER_OWNER = "0x000000000000000000000000000000006f776e72"
_SIM_BALANCE_WEI = 10 ** 20
_TX_GAS = 8_000_000
_SLOT0 = "0x3850c7bd"

RpcFn = Callable[[str, str, list], Any]


class SimulationError(RuntimeError):
    """The node could not run the simulation (says nothing about the trade)."""


def _http_rpc(endpoint: str, method: str, params: list) -> Any:
    import requests

    # Exception text from requests contains the URL, and with it any API key.
    try:
        reply = requests.post(
            endpoint, timeout=15,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).json()
    except Exception as ex:
        raise SimulationError(f"{method}: {type(ex).__name__}") from None
    if not isinstance(reply, dict) or reply.get("result") is None:
        error = reply.get("error") if isinstance(reply, dict) else reply
        message = error.get("message") if isinstance(error, dict) else error
        raise SimulationError(f"{method}: {_printable(str(message))}")
    return reply["result"]


def create_address(sender: str, nonce: int = 0) -> str:
    """Address of the contract `sender` creates at `nonce` (0..127)."""
    from eth_utils import keccak

    if not 0 <= nonce <= 0x7F:
        raise ValueError("nonce must be 0..127")
    body = b"\x94" + bytes.fromhex(sender[2:]) + (b"\x80" if nonce == 0 else bytes([nonce]))
    return "0x" + keccak(bytes([0xC0 + len(body)]) + body)[12:].hex()


def _selectors() -> Dict[str, str]:
    from eth_utils import keccak

    names = ("InsufficientProfit(uint256,uint256)", "SlippageExceeded(uint256,uint256)",
             "OwnableUnauthorizedAccount(address)", "EnforcedPause()",
             "UnsupportedProtocol(uint8)", "UnexpectedSwapCallback(address)",
             "SwapCallbackOverpay(uint256,uint256)", "InvalidStepCount(uint256)")
    return {keccak(text=n)[:4].hex(): n.split("(")[0] for n in names}


def _printable(text: str) -> str:
    """One bounded line without control characters. Revert text is chosen by the
    contract that reverted, and it is shown on the operator's terminal."""
    return "".join(c if c.isprintable() else " " for c in text[:160]).strip()


def decode_revert(call: Dict[str, Any]) -> str:
    """Why a simulated call reverted, in words where the error is known."""
    error = call.get("error") if isinstance(call.get("error"), dict) else {}
    data = str(error.get("data") or call.get("returnData") or "0x")
    raw = data[2:] if data.startswith("0x") else data
    if raw[:8] == "08c379a0":
        try:
            body = bytes.fromhex(raw[8:])
            size = int.from_bytes(body[32:64], "big")
            return _printable(body[64:64 + size].decode("utf-8", "replace"))
        except ValueError:
            pass
    name = _selectors().get(raw[:8])
    if name in ("SlippageExceeded", "InsufficientProfit") and len(raw) >= 136:
        got, need = int(raw[8:72], 16), int(raw[72:136], 16)
        return f"{name}(got {got}, needed {need})"
    return name or _printable(str(error.get("message") or "execution reverted")) + (f" [{raw[:8]}]" if raw else "")


def _revert_amounts(call: Dict[str, Any], error_name: str) -> Optional[List[int]]:
    """The two uint256 arguments if `call` reverted with `error_name`."""
    error = call.get("error") if isinstance(call.get("error"), dict) else {}
    raw = str(error.get("data") or "")[2:]
    if len(raw) < 136 or _selectors().get(raw[:8]) != error_name:
        return None
    return [int(raw[8:72], 16), int(raw[72:136], 16)]


def unavailable(reason: str) -> Dict[str, Any]:
    return {"status": UNAVAILABLE, "reason": reason}


class MainnetSimulator:
    """Runs opportunities on live mainnet state. `rpc(endpoint, method, params)`
    is injectable, so tests need no network."""

    def __init__(self, endpoints: Optional[Sequence[str]] = None, rpc: RpcFn = _http_rpc):
        self._endpoints: Optional[List[str]] = list(endpoints) if endpoints is not None else None
        self._rpc = rpc
        self._bytecode: Optional[str] = None

    def _endpoint_list(self) -> List[str]:
        if self._endpoints is None:
            from jdl_flash import flash_loan_engine as engine
            self._endpoints = engine.paper_mainnet_rpc_endpoints()
        return self._endpoints

    def _deploy_data(self, owner: str) -> str:
        from jdl_flash import deploy_receiver as dr
        from jdl_flash import flash_loan_engine as engine

        if self._bytecode is None:
            with open(dr.ARTIFACT) as fh:
                self._bytecode = json.load(fh)["bytecode"].removeprefix("0x")
        args = b"".join(engine._abi_w_addr(a) for a in (
            owner, dr.AAVE_V3_POOL, dr.UNI_V3_ROUTER, dr.BALANCER_VAULT))
        return "0x" + self._bytecode + args.hex()

    @staticmethod
    def _calldata(opp: Any) -> List[str]:
        """[live calldata, the same without the MIN_PROFIT_USD floor]."""
        from jdl_flash import flash_loan_engine as engine

        live = engine.build_initiate_calldata(opp)
        if not live:
            raise ValueError("calldata could not be built")
        steps = [tuple(s) for s in engine.build_swap_steps(opp)]
        last = steps[-1]
        steps[-1] = last[:5] + (0,) + last[6:]
        args = (engine._abi_w_addr(opp.asset) + engine._abi_w_uint(engine._loan_base(opp))
                + engine._abi_w_uint(0x60) + engine._encode_steps_param(steps))
        return [live, "0x" + (engine._INIT_SELECTOR + args).hex()]

    def simulate(self, opp: Any, owner: str = "", receiver: str = "") -> Dict[str, Any]:
        """Execute `opp` on the newest mainnet block and report what it did.

        `receiver` is a deployed mainnet receiver to execute through; empty
        deploys the packaged one inside the simulation. Tries each endpoint in
        turn and returns an UNAVAILABLE result, never an estimate, if none can
        run it.
        """
        owner = (owner or _PLACEHOLDER_OWNER).lower()
        try:
            datas = self._calldata(opp)
            deploy = None if receiver else self._deploy_data(owner)
        except Exception as ex:
            return unavailable(f"{type(ex).__name__}: {ex}")
        reason = "no Arbitrum One RPC endpoint configured"
        endpoints = self._endpoint_list()
        for endpoint in list(endpoints):
            try:
                out = self._run(endpoint, opp, owner, receiver, deploy, datas)
            except Exception as ex:
                reason = str(ex) if isinstance(ex, SimulationError) else f"{type(ex).__name__}: {ex}"
                logger.info("mainnet_sim: endpoint skipped: %s", reason)
                continue
            if endpoints[0] != endpoint:           # start with the one that works next time
                endpoints.remove(endpoint)
                endpoints.insert(0, endpoint)
            return out
        return unavailable(reason)

    def _run(self, endpoint: str, opp: Any, owner: str, receiver: str,
             deploy: Optional[str], datas: List[str]) -> Dict[str, Any]:
        from jdl_flash import flash_loan_engine as engine

        block = self._rpc(endpoint, "eth_getBlockByNumber", ["latest", False])
        base_fee = block["baseFeePerGas"]
        target = receiver.lower() or create_address(_DEPLOYER)

        def tx(sender: str, data: str, to: Optional[str] = None) -> Dict[str, str]:
            call = {"from": sender, "input": data, "gas": hex(_TX_GAS), "gasPrice": base_fee}
            if to:
                call["to"] = to
            return call

        calls = [tx(_DEPLOYER, deploy)] if deploy else []
        calls.append(tx(_DEPLOYER, _SLOT0, engine.PriceFeed.WETH_USDC_POOL))
        calls += [tx(owner, data, target) for data in datas]
        balance = hex(_SIM_BALANCE_WEI)
        reply = self._rpc(endpoint, "eth_simulateV1", [{"blockStateCalls": [{
            "blockOverrides": {"time": block["timestamp"], "baseFeePerGas": base_fee},
            "stateOverrides": {_DEPLOYER: {"balance": balance, "nonce": "0x0"},
                               owner: {"balance": balance}},
            "calls": calls,
        }]}, block["number"]])
        done = reply[0]["calls"]
        if len(done) != len(calls):
            raise SimulationError("eth_simulateV1 returned an incomplete result")
        if deploy and int(done[0]["status"], 16) != 1:
            raise SimulationError(f"receiver deployment failed: {decode_revert(done[0])}")
        price, live, unfloored = done[-3:]
        if int(price["status"], 16) != 1:
            raise SimulationError("ETH price read failed")
        sqrt_price = int(price["returnData"][2:66], 16)
        eth_usd = (sqrt_price / 2 ** 96) ** 2 * 1e12
        if eth_usd <= 0:
            raise SimulationError("ETH price read returned zero")

        live_ok = int(live["status"], 16) == 1
        # Without the floor the loan can still settle; otherwise the live
        # transaction is the one that would have reverted on-chain.
        used = unfloored if not live_ok and int(unfloored["status"], 16) == 1 else live
        settled = int(used["status"], 16) == 1
        gas_used, gas_price = int(used["gasUsed"], 16), int(base_fee, 16)
        gas_usd = gas_used * gas_price / 1e18 * eth_usd
        out: Dict[str, Any] = {
            "status": SETTLED if settled else REVERTED,
            "live_tx_succeeds": live_ok,
            "reason": "" if live_ok else decode_revert(live),
            "block": int(block["number"], 16),
            "block_time": int(block["timestamp"], 16),
            "receiver": "configured" if receiver else "simulated deployment",
            "loan_base": engine._loan_base(opp),
            "premium_base": None, "profit_base": 0,
            "profit_usd": 0.0, "shortfall_usd": None,
            "gas_used": gas_used, "gas_price_wei": gas_price,
            "gas_cost_wei": gas_used * gas_price,
            "eth_usd": eth_usd, "gas_usd": gas_usd, "net_usd": -gas_usd,
        }
        if not settled:
            # live: SlippageExceeded(what the swaps returned, floor)
            # unfloored: InsufficientProfit(gain, Aave's premium)
            swaps = _revert_amounts(live, "SlippageExceeded")
            owed = _revert_amounts(unfloored, "InsufficientProfit")
            if owed:
                out["premium_base"] = owed[1]
            decimals = engine._USD_STABLES.get(str(opp.asset).lower())
            if swaps and owed and decimals is not None:
                out["shortfall_usd"] = (
                    out["loan_base"] + owed[1] - swaps[0]) / 10 ** decimals
            return out
        receipt = {"status": 1, "logs": used["logs"], "gasUsed": gas_used,
                   "effectiveGasPrice": gas_price}
        booked = engine.realized_outcome(receipt, opp.asset, target, owner, "DIRECT", eth_usd)
        event = _arbitrage_event(used["logs"], target)
        if booked is None or booked[1] is None or event is None:
            raise SimulationError("the simulated receipt could not be read")
        out.update(premium_base=event["premium"], profit_base=event["profit"],
                   profit_usd=booked[0], gas_usd=booked[1], net_usd=booked[0] - booked[1])
        return out


def _arbitrage_event(logs: list, receiver: str) -> Optional[Dict[str, int]]:
    """premium and profit (base units) from the receiver's ArbitrageExecuted."""
    from eth_utils import keccak

    topic = "0x" + keccak(
        text="ArbitrageExecuted(address,uint256,uint256,uint256,uint256,uint256)").hex()
    for log in logs:
        if (str(log["address"]).lower() == receiver.lower()
                and log["topics"] and log["topics"][0].lower() == topic):
            data = bytes.fromhex(log["data"][2:])
            return {"premium": int.from_bytes(data[32:64], "big"),
                    "profit": int.from_bytes(data[64:96], "big")}
    return None

"""
test_rpc_pool.py — several RPC endpoints behind one web3 provider.

Hermetic: the endpoints are real HTTP servers on 127.0.0.1.
Run: cd python && python3 jdl_flash/test_rpc_pool.py
"""
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from jdl_flash.test_db_guard import IsolatedDatabase

_SUITE_DB = IsolatedDatabase(prefix="jdl_rpc_pool_test_")

import jdl_flash.flash_loan_engine as engine
from jdl_flash import rpc_pool

_SUITE_DB.apply_to(engine)

passed = failed = 0


def check(cond, msg: str, detail: str = "") -> None:
    global passed, failed
    if cond:
        passed += 1
        print(f"  PASS {msg}")
    else:
        failed += 1
        print(f"  FAIL {msg} {detail}")


class Node:
    """A JSON-RPC node. `mode`: ok, 429, limited, html, reverts, nomethod, slow."""
    def __init__(self, block=1, chain=42161, mode="ok", delay=1.0):
        self.block, self.chain, self.mode, self.delay = block, chain, mode, delay
        self.seen = []
        node = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                node.seen.append(req["method"])
                if node.mode == "reset":
                    node.mode = "ok"
                    self.close_connection = True
                    self.connection.shutdown(2)
                    return
                if node.mode == "drip":
                    self.send_response(200)
                    self.send_header("Content-Length", "100")
                    self.end_headers()
                    try:
                        for _ in range(40):
                            self.wfile.write(b" ")
                            self.wfile.flush()
                            time.sleep(0.1)
                    except OSError:
                        pass
                    return
                status, body = node.answer(req)
                try:
                    self.send_response(status)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}/secret-key"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def answer(self, req):
        out = {"jsonrpc": "2.0", "id": req["id"]}
        if self.mode == "slow":
            time.sleep(self.delay)
        if self.mode == "401":
            out["error"] = {"code": -32000, "message": "Must be logged in"}
            return 401, json.dumps(out).encode()
        if self.mode == "429":
            return 429, b"slow down"
        if self.mode == "html":
            return 502, b"<html>bad gateway</html>"
        errors = {"aborted": (-32000, "execution aborted (timeout = 5s)"),
                  "limited": (-32005, "rate limit exceeded"),
                  "reverts": (3, "execution reverted: nope"),
                  "indexing": (-32000, "transaction indexing is in progress"),
                  "nomethod": (-32601, "method not found")}
        if self.mode in errors:
            code, message = errors[self.mode]
            out["error"] = {"code": code, "message": message}
        else:
            out["result"] = {"eth_chainId": hex(self.chain),
                             "eth_blockNumber": hex(self.block)}.get(req["method"], "0x")
        return 200, json.dumps(out).encode()


def _block(pool):
    return int(pool.make_request("eth_blockNumber", [])["result"], 16)


def test_connect():
    a, b, wrong, dead = Node(1), Node(2), Node(3, chain=1), Node(4, mode="html")
    pool = rpc_pool.connect_pool([dead.url, a.url, wrong.url, b.url, a.url], 42161)
    check(pool.urls == [dead.url, a.url, b.url] and pool.active_url == a.url,
          "drops the wrong chain and duplicates, keeps order, starts on a working one",
          str(pool.urls))
    check(_block(pool) == 1 and "eth_blockNumber" not in b.seen,
          "a healthy pool reads from one endpoint, so prices share a block")
    check(rpc_pool.connect_pool([wrong.url, dead.url], 42161) is None,
          "no usable endpoint gives None")
    slow = [Node(mode="slow", delay=0.6) for _ in range(4)]
    start = time.monotonic()
    pool = rpc_pool.connect_pool([n.url for n in slow], 42161)
    check(len(pool.urls) == 4 and time.monotonic() - start < 1.8,
          "endpoints are probed in parallel", f"{time.monotonic() - start:.2f}s")


def test_late_endpoint():
    late, b = Node(1, mode="slow", delay=0.5), Node(2)
    pool = rpc_pool.connect_pool([late.url, b.url], 42161, grace=0.1, bench=0.6)
    check(_block(pool) == 2, "starts without waiting for a late endpoint")
    late.mode = "ok"
    time.sleep(0.7)
    check(_block(pool) == 1, "a late endpoint is used once it has answered")
    wrong, b = Node(1, chain=1, mode="slow", delay=0.5), Node(2)
    pool = rpc_pool.connect_pool([wrong.url, b.url], 42161, grace=0.05, bench=0.0)
    wrong.mode = "ok"
    time.sleep(0.6)
    check(_block(pool) == 2 and "eth_blockNumber" not in wrong.seen and pool.urls == [b.url],
          "a late endpoint on the wrong chain is never read")


def test_deadline():
    pool = rpc_pool.PooledProvider([Node(mode="drip").url], timeout=0.4)
    for method in ("eth_blockNumber", "eth_sendRawTransaction"):
        start = time.monotonic()
        try:
            pool.make_request(method, [])
            check(False, f"{method}: a dripping reply is given up on")
        except ConnectionError:
            check(time.monotonic() - start < 2.0, f"{method}: a dripping reply is given up on")


def test_failover():
    for mode in ("429", "limited", "html", "401", "aborted"):
        a, b, served = Node(1), Node(2), []
        pool = rpc_pool.PooledProvider([a.url, b.url], bench=0.4, on_active=served.append)
        a.mode = mode
        check(_block(pool) == 2 and served == [b.url] and pool.active_url == b.url,
              f"{mode}: the same request is answered by the next endpoint")
        asked = len(a.seen)
        check(_block(pool) == 2 and len(a.seen) == asked, f"{mode}: the bad endpoint is passed over")
        a.mode = "ok"
        time.sleep(0.45)
        check(_block(pool) == 1 and served[-1] == a.url, f"{mode}: preferred again after recovery")
    for mode, what in (("nomethod", "a method one node lacks"), ("indexing", "a lookup one node cannot answer yet")):
        a, b = Node(1, mode=mode), Node(2)
        pool = rpc_pool.PooledProvider([a.url, b.url])
        check(_block(pool) == 2, f"{what} is asked of the next")
        a.mode = "ok"
        check(_block(pool) == 1, f"{what} does not set the endpoint aside")
    a, b = Node(1, mode="reset"), Node(2)
    pool = rpc_pool.PooledProvider([a.url, b.url])
    check(_block(pool) == 1 and not b.seen, "one dropped connection is retried in place")
    a, b = Node(mode="reverts"), Node(2)
    pool = rpc_pool.PooledProvider([a.url, b.url])
    check(pool.make_request("eth_call", [])["error"]["code"] == 3 and not b.seen,
          "a revert is an answer, not an endpoint failure")


def test_hedge():
    a, b = Node(1, mode="slow", delay=2.0), Node(2)
    pool = rpc_pool.PooledProvider([a.url, b.url], hedge=0.2)
    start = time.monotonic()
    check(_block(pool) == 2 and time.monotonic() - start < 1.5,
          "a slow endpoint is raced by the next", f"{time.monotonic() - start:.2f}s")


def test_all_down():
    a, b = Node(mode="429"), Node(mode="html")
    pool = rpc_pool.PooledProvider([a.url, b.url])
    try:
        _block(pool)
        check(False, "all endpoints down raises")
    except ConnectionError as ex:
        check("secret-key" not in str(ex) and "429" in str(ex),
              "all endpoints down raises, without URLs", str(ex))
    check(pool.is_connected() is False, "all endpoints down is not connected")
    pool = rpc_pool.PooledProvider([Node(mode="limited").url])
    check(pool.make_request("eth_call", [])["error"]["code"] == -32005,
          "the node's own error is returned when nobody can answer")


def test_send_once():
    a, b = Node(mode="limited"), Node(2)
    pool = rpc_pool.PooledProvider([a.url, b.url])
    reply = pool.make_request("eth_sendRawTransaction", ["0x01"])
    check("error" in reply and not b.seen, "a transaction is never re-sent elsewhere")
    pool.make_request("eth_sendRawTransaction", ["0x02"])
    check(len(b.seen) == 1, "the next transaction avoids the endpoint that refused")
    a, b = Node(mode="slow", delay=0.6), Node(2)
    pool = rpc_pool.PooledProvider([a.url, b.url], hedge=0.1)
    pool.make_request("eth_sendRawTransaction", ["0x01"])
    check(a.seen == ["eth_sendRawTransaction"] and not b.seen, "a slow send is not raced")


def test_batched_quotes():
    from jdl_flash import venues
    from jdl_flash.fx_engine import MULTICALL3, _w_uint
    pools = [venues.Pool(venues.VENUES[0], fee, "0x" + f"{fee:040x}") for fee in (100, 500, 3000)]
    calls = []

    class _Eth:
        broken = False

        def call(self, tx, block_identifier="latest"):
            calls.append((tx["to"], block_identifier))
            if tx["to"].lower() != MULTICALL3.lower():
                return _w_uint(7)
            if self.broken:
                raise ValueError("no multicall here")
            results = [_w_uint(900)] + [_w_uint(n) for n in (11, 12)] + [None]
            elems = [_w_uint(int(r is not None)) + _w_uint(0x40) + (
                _w_uint(32) + r if r else _w_uint(0)) for r in results]
            offsets, at = [], 32 * len(elems)
            for e in elems:
                offsets.append(_w_uint(at))
                at += len(e)
            return _w_uint(0x20) + _w_uint(len(elems)) + b"".join(offsets) + b"".join(elems)

    eth = _Eth()
    feed = type("Feed", (), {"_w3": type("W3", (), {"eth": eth})(), "chain_id": 42161})()
    scanner = engine.RealQuoteScanner(feed, pools=pools, contract="")
    asks = [(p, engine.USDC_NATIVE, engine.WETH_ARB_T, 10 ** 6) for p in pools]
    outs, block = scanner.quote_pools(asks)
    check(outs == [11, 12, 7] and block == 900 and len(calls) == 2,
          "quotes come in one call; a missing one is asked alone", f"{outs} {block} {calls}")
    calls.clear()
    scanner.quote_pools(asks, block)
    check(calls[0][1] == 900, "the second leg is priced at the first leg's block", str(calls))
    eth.broken = True
    outs, block = scanner.quote_pools(asks)
    check(outs == [7, 7, 7] and block is None, "without multicall every pool is asked alone")


def test_engine():
    a, b = Node(1), Node(2)
    names = ("RPC_ENDPOINTS", "CHAIN_ID", "ACTIVE_RPC", "_W3_SINGLETON", "_PAPER_W3_SINGLETON",
             "paper_mainnet_rpc_endpoints")
    saved = {k: getattr(engine, k) for k in names}
    try:
        engine.RPC_ENDPOINTS, engine.CHAIN_ID = [a.url, b.url], 42161
        engine.paper_mainnet_rpc_endpoints = lambda env=None: [a.url, b.url]
        engine.reset_w3()
        engine.reset_paper_w3()
        w3, paper = engine.get_w3(), engine.get_paper_w3()
        a.seen.clear()
        w3.eth.call({"to": "0x" + "11" * 20, "data": "0x"})
        check(a.seen == ["eth_call"], "eth_call is one request, not two", str(a.seen))
        check(engine._blk(w3) == 1 and engine.ACTIVE_RPC == a.url and engine.get_w3() is w3,
              "get_w3 returns one cached connection over the pool")
        a.mode = "429"
        check(engine._blk(w3) == 2 and engine.ACTIVE_RPC == b.url,
              "the engine's reads fail over and ACTIVE_RPC follows")
        engine.ACTIVE_RPC = "unchanged"
        check(engine._blk(paper) == 2 and engine.ACTIVE_RPC == "unchanged",
              "paper pricing fails over without touching ACTIVE_RPC")
        b.mode = "429"
        engine.reset_w3()
        check(engine.get_w3() is None, "get_w3 is None when nothing answers")
    finally:
        for k, v in saved.items():
            setattr(engine, k, v)


def main() -> int:
    if not engine.WEB3_OK:
        print("web3 6.20.4 is required (see python/requirements.txt)")
        return 1
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            print(f"\n── {name}")
            fn()
    print(f"\n{passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

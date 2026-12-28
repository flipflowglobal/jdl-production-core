"""
rpc_pool.py — one web3 provider backed by several RPC endpoints at once.

`connect_pool` asks every endpoint for its chain id in parallel and keeps them in
the caller's order (the engine lists the operator's own endpoints before the
public ones). One on the wrong chain is never used; one that did not answer yet
is checked again before its first use. Each request then goes to the first
healthy endpoint:

  * it fails or is rate limited: the next endpoint is asked immediately;
  * it is slow (HEDGE_SEC): the next endpoint is asked as well, and whichever
    answers first is used.

An endpoint that failed or was too slow is passed over for BENCH_SEC, then
preferred again. Reads are not spread across endpoints on purpose: nodes sit at
slightly different blocks, and comparing pool prices from different blocks would
show edges that do not exist.

A signed transaction is sent to one endpoint only and never retried here. After
a timeout nobody knows whether it was accepted, and a second node's "already
known" would make a sent trade look like a failed one.
"""
from __future__ import annotations

import queue
import threading
import time
from typing import Any, Callable, List, Optional, Sequence

import requests
from requests.adapters import HTTPAdapter
from web3.providers.base import JSONBaseProvider

TIMEOUT_SEC = 8.0     # one HTTP request; a read may take twice this in total
HEDGE_SEC = 1.5       # silence after which the next endpoint is asked too
BENCH_SEC = 30.0      # how long a failed endpoint is passed over
PROBE_GRACE_SEC = 2.0  # after the first good endpoint, wait this long for others

_SEND_METHODS = frozenset({"eth_sendRawTransaction", "eth_sendTransaction"})
# Errors about the endpoint rather than the request; another node may answer.
_LIMIT_CODES = frozenset({429, -32005, -32029, -32001, -32002})
_LIMIT_WORDS = ("rate limit", "too many requests", "request limit", "quota",
                "capacity", "unauthorized", "authenticat", "api key", "inactive",
                "unavailable", "timeout", "timed out", "route your request")
_LIMIT_HTTP = frozenset({401, 402, 403, 408, 429})
_NODE_WORDS = ("header not found", "missing trie node", "unknown block", "indexing is in progress")
# Codes a healthy node uses to refuse the request itself (revert, bad params,
# rejected transaction). Any other code is taken as the node's own trouble.
_ANSWER_CODES = frozenset({3, -32000, -32003, -32602})


class EndpointError(ConnectionError):
    """An endpoint gave no usable answer. Never contains its URL (API keys)."""
    not_sent = False


class NotSentError(EndpointError):
    """The request certainly never reached a node."""
    not_sent = True


def _error_kind(response: Any) -> str:
    """'' for an answer, 'limit' or 'node' for an error another node may not give."""
    error = response.get("error") if isinstance(response, dict) else None
    if not error:
        return ""
    code = error.get("code") if isinstance(error, dict) else None
    text = str(error.get("message") if isinstance(error, dict) else error).lower()
    if "revert" in text:
        return ""
    if code in _LIMIT_CODES or any(w in text for w in _LIMIT_WORDS):
        return "limit"
    if code not in _ANSWER_CODES or any(w in text for w in _NODE_WORDS):
        return "node"
    return ""


class _Endpoint:
    def __init__(self, url: str):
        self.url = url
        self.session = requests.Session()      # keeps the TLS connection open
        for scheme in ("http://", "https://"):
            self.session.mount(scheme, HTTPAdapter(pool_maxsize=32))   # swarm threads
        self.benched_until = 0.0
        self.verified = False                  # reported the expected chain id


class PooledProvider(JSONBaseProvider):
    """web3 provider over `urls`; `on_active(url)` is told when the serving one
    changes. With a `chain_id`, an endpoint must report it before it is used."""

    def __init__(self, urls: Sequence[str], timeout: float = TIMEOUT_SEC,
                 hedge: float = HEDGE_SEC, bench: float = BENCH_SEC,
                 on_active: Optional[Callable[[str], None]] = None,
                 chain_id: Optional[int] = None):
        super().__init__()
        if not urls:
            raise ValueError("PooledProvider needs at least one endpoint")
        self._endpoints = [_Endpoint(u) for u in urls]
        self._timeout, self._hedge, self._bench = timeout, hedge, bench
        self._on_active = on_active
        self._chain_id = chain_id
        for endpoint in self._endpoints:
            endpoint.verified = chain_id is None
        self._lock = threading.Lock()
        self.active_url = self._endpoints[0].url

    @property
    def urls(self) -> List[str]:
        return [e.url for e in self._endpoints]

    def _order(self) -> List[_Endpoint]:
        now = time.monotonic()
        return sorted(self._endpoints, key=lambda e: e.benched_until > now)   # stable

    def _post(self, endpoint: _Endpoint, body: bytes, retry: bool = True) -> Any:
        try:
            reply = endpoint.session.post(
                endpoint.url, data=body, timeout=self._timeout,
                headers={"Content-Type": "application/json"})
        except requests.RequestException as ex:
            # A server closing an idle connection is not a fault: reconnect once.
            if (retry and isinstance(ex, requests.ConnectionError)
                    and not isinstance(ex, requests.Timeout)):
                return self._post(endpoint, body, retry=False)
            reason = getattr(ex.args[0] if ex.args else None, "reason", None)
            unreached = (isinstance(ex, requests.ConnectTimeout)
                         or type(reason).__name__ in ("NewConnectionError", "NameResolutionError"))
            raise (NotSentError if unreached else EndpointError)(type(ex).__name__) from None
        status = reply.status_code
        if (status in _LIMIT_HTTP or status >= 500) and b"revert" not in reply.content.lower():
            turned_away = status in _LIMIT_HTTP and status != 408
            raise (NotSentError if turned_away else EndpointError)(f"HTTP {status}")
        try:
            out = self.decode_rpc_response(reply.content)
        except Exception:
            raise EndpointError(f"HTTP {reply.status_code}, not JSON-RPC") from None
        if not isinstance(out, dict) or ("result" not in out and not out.get("error")):
            raise EndpointError(f"HTTP {reply.status_code}, not JSON-RPC")
        return out

    def verify(self, endpoint: _Endpoint) -> bool:
        """True once `endpoint` has reported the pool's chain id. One on another
        chain is dropped; one that does not answer raises EndpointError."""
        if not endpoint.verified:
            reply = self._post(endpoint, self.encode_rpc_request("eth_chainId", []))
            try:
                found = int(reply["result"], 16)
            except (KeyError, TypeError, ValueError):
                raise EndpointError("no chain id") from None
            if found != self._chain_id:
                with self._lock:
                    self._endpoints = [e for e in self._endpoints if e is not endpoint]
                return False
            endpoint.verified = True
        return True

    def _served_by(self, endpoint: _Endpoint) -> None:
        with self._lock:
            if endpoint.url != self.active_url:
                self.active_url = endpoint.url
                if self._on_active:
                    self._on_active(endpoint.url)

    def _send(self, endpoint: _Endpoint, body: bytes) -> Any:
        """One attempt on one endpoint, bounded in time. A fault moves the *next*
        transaction elsewhere; this one is not offered to another node."""
        answer: "queue.Queue" = queue.Queue()

        def attempt() -> None:
            try:
                try:
                    ready = self.verify(endpoint)
                except EndpointError as ex:
                    raise NotSentError(str(ex)) from None
                if not ready:
                    raise NotSentError("wrong chain")
                answer.put((self._post(endpoint, body, retry=False), None))
            except Exception as ex:
                answer.put((None, ex))

        threading.Thread(target=attempt, daemon=True).start()
        try:
            reply, error = answer.get(timeout=2 * self._timeout)
        except queue.Empty:
            reply, error = None, EndpointError("no reply in time")
        if error or _error_kind(reply):
            self._set_aside(endpoint)
        if getattr(error, "not_sent", False):
            raise NotSentError(f"send: {error}; nothing was sent") from None
        if error:
            raise EndpointError(f"send: {error}; the transaction may still be mined") from None
        return reply

    def _set_aside(self, endpoint: _Endpoint) -> None:
        endpoint.benched_until = time.monotonic() + self._bench

    def make_request(self, method: Any, params: Any) -> Any:
        body = self.encode_rpc_request(method, params)
        waiting = self._order()
        if not waiting:
            raise EndpointError("no RPC endpoint is on the expected chain")
        if str(method) in _SEND_METHODS:
            self._served_by(waiting[0])
            return self._send(waiting[0], body)

        answers: "queue.Queue" = queue.Queue()

        def ask(endpoint: _Endpoint) -> None:
            try:
                if not self.verify(endpoint):
                    raise EndpointError("wrong chain")
                answers.put((endpoint, self._post(endpoint, body), None))
            except Exception as ex:
                answers.put((endpoint, None, ex))

        silent: List[_Endpoint] = []           # asked, no reply yet

        def ask_next() -> None:
            endpoint = waiting.pop(0)
            silent.append(endpoint)
            threading.Thread(target=ask, args=(endpoint,), daemon=True).start()

        ask_next()
        error_reply, failures = None, []
        deadline = time.monotonic() + 2 * self._timeout
        while silent:
            left = deadline - time.monotonic()
            if left <= 0:
                for endpoint in silent:
                    self._set_aside(endpoint)
                failures.append("no reply in time")
                break
            try:
                endpoint, reply, error = answers.get(
                    timeout=min(left, self._hedge) if waiting else left)
            except queue.Empty:
                if waiting:
                    ask_next()
                continue
            earlier = silent[:silent.index(endpoint)]
            silent.remove(endpoint)
            kind = "limit" if error else _error_kind(reply)
            if not kind:
                for slower in earlier:
                    self._set_aside(slower)
                self._served_by(endpoint)
                return reply
            if kind == "limit":
                self._set_aside(endpoint)
            if error:
                failures.append(str(error))
            else:
                error_reply = reply
            if waiting:
                ask_next()
        if error_reply is not None:
            return error_reply                 # web3 raises it like any RPC error
        raise EndpointError(f"no RPC endpoint answered ({', '.join(failures)})")

    def is_connected(self, show_traceback: bool = False) -> bool:
        try:
            return "result" in self.make_request("eth_chainId", [])
        except EndpointError:
            if show_traceback:
                raise
            return False

    isConnected = is_connected                 # web3 5 name


def connect_pool(urls: Sequence[str], chain_id: int, grace: float = PROBE_GRACE_SEC,
                 **options: Any) -> Optional[PooledProvider]:
    """A provider over the endpoints in `urls` on `chain_id`, or None if none answers.
    One that is late or failing stays in the pool, set aside and still unverified."""
    pool = PooledProvider(list(dict.fromkeys(urls)), chain_id=chain_id, **options)
    endpoints = list(pool._endpoints)
    results: "queue.Queue" = queue.Queue()

    def probe(endpoint: _Endpoint) -> None:
        try:
            results.put(pool.verify(endpoint))
        except Exception:
            results.put(False)

    for endpoint in endpoints:
        threading.Thread(target=probe, args=(endpoint,), daemon=True).start()
    found = False
    deadline = time.monotonic() + 2 * pool._timeout
    for _ in endpoints:
        try:
            ok = results.get(timeout=max(0.0, deadline - time.monotonic()))
        except queue.Empty:
            break
        if ok and not found:
            found = True
            deadline = min(deadline, time.monotonic() + grace)
    if not found:
        return None
    for endpoint in endpoints:
        if not endpoint.verified:
            pool._set_aside(endpoint)
    pool.active_url = pool._order()[0].url
    return pool

"""JSON-RPC client for a subtensor node over HTTP(S), standard library only.

Substrate nodes answer HTTP POST on the same port as websockets, so ws:// and
wss:// URLs are accepted and mapped to http:// and https://. Calls are sent as
JSON-RPC batches over one keep-alive connection to keep the load on the node
low: a full snapshot is a handful of HTTP requests.
"""

import http.client
import json
import logging
import time
import urllib.parse
from dataclasses import dataclass

log = logging.getLogger(__name__)


class RpcError(RuntimeError):
    pass


@dataclass
class RpcStats:
    requests: int = 0  # HTTP round trips
    calls: int = 0  # JSON-RPC calls (each call in a batch counts)
    bytes_received: int = 0
    seconds: float = 0.0

    def summary(self) -> str:
        def count(n: int, noun: str) -> str:
            return f"{n} {noun}" if n == 1 else f"{n} {noun}s"

        return (f"{count(self.requests, 'request')}, {count(self.calls, 'call')}, "
                f"{self.bytes_received / 1e6:.2f} MB, {self.seconds:.2f}s")


class Rpc:
    def __init__(self, url: str, timeout: float = 60.0, retries: int = 3):
        parts = urllib.parse.urlsplit(url)
        scheme = {"ws": "http", "wss": "https"}.get(parts.scheme, parts.scheme)
        if scheme not in ("http", "https"):
            raise ValueError(f"unsupported node URL: {url}")
        self.url = url
        self._tls = scheme == "https"
        self._host = parts.hostname
        self._port = parts.port or (443 if self._tls else 80)
        self._path = parts.path or "/"
        self._timeout = timeout
        self._retries = retries
        self._conn: http.client.HTTPConnection | None = None
        self.stats = RpcStats()

    def _connection(self) -> http.client.HTTPConnection:
        if self._conn is None:
            cls = http.client.HTTPSConnection if self._tls else http.client.HTTPConnection
            self._conn = cls(self._host, self._port, timeout=self._timeout)
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _post(self, body: bytes) -> bytes:
        delay = 1.0
        for attempt in range(1, self._retries + 1):
            started = time.monotonic()
            try:
                conn = self._connection()
                conn.request("POST", self._path, body, {"Content-Type": "application/json",
                                                        "User-Agent": "dtaostats-backend"})
                response = conn.getresponse()
                data = response.read()
                if response.status != 200:
                    raise RpcError(f"HTTP {response.status}: {data[:200]!r}")
                return data
            except (OSError, http.client.HTTPException, RpcError) as err:
                self.close()
                if attempt == self._retries:
                    raise RpcError(f"{self.url}: {err}") from err
                log.warning("node request failed (%s), retry %d/%d in %.0fs",
                            err, attempt, self._retries - 1, delay)
                time.sleep(delay)
                delay *= 2
            finally:
                self.stats.requests += 1
                self.stats.seconds += time.monotonic() - started
        raise AssertionError("unreachable")

    def batch(self, calls: list[tuple[str, list]]) -> list:
        """Run several calls in one HTTP request; results in call order."""
        if not calls:
            return []
        payload = [{"jsonrpc": "2.0", "id": i, "method": m, "params": p} for i, (m, p) in enumerate(calls)]
        data = self._post(json.dumps(payload).encode())
        self.stats.calls += len(calls)
        self.stats.bytes_received += len(data)
        replies = json.loads(data)
        if isinstance(replies, dict):  # some servers answer a failed batch with one error object
            raise RpcError(f"batch rejected: {replies.get('error', replies)}")
        by_id = {r.get("id"): r for r in replies}
        results = []
        for i, (method, _) in enumerate(calls):
            reply = by_id.get(i)
            if reply is None:
                raise RpcError(f"{method}: no reply")
            if "error" in reply:
                raise RpcError(f"{method}: {reply['error'].get('message', reply['error'])}")
            results.append(reply["result"])
        return results

    def call(self, method: str, *params):
        return self.batch([(method, list(params))])[0]

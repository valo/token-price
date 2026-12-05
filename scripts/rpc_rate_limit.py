"""Pace HTTP JSON-RPC attempts, including Web3's provider-level retries."""

import functools
import logging
import math
import os
import threading
import time
from datetime import timezone
from email.utils import parsedate_to_datetime

from requests.exceptions import HTTPError
from web3 import HTTPProvider


logger = logging.getLogger(__name__)


class RpcRateLimitError(RuntimeError):
    """The node is throttling us, or its local RPC queue is full."""

    def __init__(self, retry_after: float = 1):
        self.retry_after = max(1, math.ceil(retry_after))
        super().__init__('Blockchain node capacity is temporarily unavailable')


def _retry_after_seconds(response):
    value = response.headers.get('Retry-After')
    if value is None:
        return 0
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            seconds = date.timestamp() - time.time()
        except (TypeError, ValueError, OverflowError, OSError):
            return 0
    return max(0, seconds) if math.isfinite(seconds) else 0


def _is_read_request(method):
    return method.startswith(('eth_get', 'net_', 'web3_')) or method in {
        'eth_call', 'eth_blockNumber', 'eth_chainId', 'eth_accounts',
        'eth_gasPrice', 'eth_estimateGas', 'eth_syncing',
    }


class RpcRateLimiter:
    def __init__(self, requests_per_second: float = 5, max_retries: int = 2,
                 backoff_seconds: float = 1, max_wait_seconds: float = 10):
        for name, value in (
            ('RPC_REQUESTS_PER_SECOND', requests_per_second),
            ('RPC_RETRY_BACKOFF_SECONDS', backoff_seconds),
            ('RPC_MAX_WAIT_SECONDS', max_wait_seconds),
        ):
            if not math.isfinite(value) or value <= 0:
                raise ValueError('{} must be a finite positive number'.format(name))
        if not isinstance(max_retries, int) or max_retries < 0:
            raise ValueError('RPC_MAX_RETRIES must be a non-negative integer')
        self.interval = 1 / requests_per_second
        self.max_retries = max_retries
        self.backoff_seconds = backoff_seconds
        self.max_wait_seconds = max_wait_seconds
        self._lock = threading.Lock()
        self._next_request = 0.0

    def _busy(self):
        return RpcRateLimitError(self._next_request - time.monotonic())

    def call(self, make_request, method):
        deadline = time.monotonic() + self.max_wait_seconds
        for attempt in range(self.max_retries + 1):
            remaining = max(0, deadline - time.monotonic())
            if not self._lock.acquire(timeout=min(remaining, threading.TIMEOUT_MAX)):
                raise self._busy()
            try:
                now = time.monotonic()
                if now >= deadline:
                    raise self._busy()
                wait = max(0, self._next_request - now)
                if wait > max(0, deadline - now):
                    raise self._busy()
                if wait:
                    time.sleep(wait)
                # Lock admission and sleep can both return late under load.
                now = time.monotonic()
                if now >= deadline:
                    raise self._busy()
                self._next_request = now + self.interval
                try:
                    # Serialize dispatch as well as scheduling: metrics and request
                    # threads cannot burst or bypass a newly observed cooldown.
                    return make_request()
                except HTTPError as error:
                    if error.response is None or error.response.status_code != 429:
                        raise
                    delay = max(
                        self.backoff_seconds * (2 ** attempt),
                        _retry_after_seconds(error.response),
                    )
                    self._next_request = max(
                        self._next_request, time.monotonic() + delay,
                    )
                    logger.warning('RPC node throttled %s; cooldown %.3fs', method, delay)
                    if attempt == self.max_retries or not _is_read_request(method):
                        # Not an HTTPError or ValueError: Web3 must not multiply
                        # these retries, nor token detection treat it as a revert.
                        raise self._busy() from None
            finally:
                self._lock.release()


def install_rpc_rate_limit():
    """Install once per worker, before Brownie creates or connects providers.

    Wrapping the raw provider method, rather than a Web3 middleware, covers
    direct isConnected() probes and each attempt of Web3's built-in retries.
    All HTTP providers in this worker share a budget and a 429 cooldown.
    """
    original = HTTPProvider.make_request
    installed = getattr(original, '_rpc_rate_limiter', None)
    if installed is not None:
        return installed
    limiter = RpcRateLimiter(
        requests_per_second=float(os.environ.get('RPC_REQUESTS_PER_SECOND', '5')),
        max_retries=int(os.environ.get('RPC_MAX_RETRIES', '2')),
        backoff_seconds=float(os.environ.get('RPC_RETRY_BACKOFF_SECONDS', '1')),
        max_wait_seconds=float(os.environ.get('RPC_MAX_WAIT_SECONDS', '10')),
    )

    @functools.wraps(original)
    def make_request(provider, method, params):
        return limiter.call(lambda: original(provider, method, params), method)

    setattr(make_request, '_rpc_rate_limiter', limiter)
    HTTPProvider.make_request = make_request
    return limiter

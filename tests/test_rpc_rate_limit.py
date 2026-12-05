import importlib
import json
import os
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional, Set
from unittest.mock import patch

from requests import Response
from requests.exceptions import HTTPError
from web3 import HTTPProvider, Web3

from scripts.rpc_rate_limit import (
    RpcRateLimitError,
    RpcRateLimiter,
    install_rpc_rate_limit,
)


class Clock:
    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@contextmanager
def rpc_stub(failures=0, retry_after=None):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            method = request['method']
            failed = server.failures > 0 and (
                server.fail_methods is None or method in server.fail_methods
            )
            if failed:
                server.failures -= 1
            status = server.failure_status if failed else 200
            server.calls.append((method, time.monotonic(), status))
            results = {
                'web3_clientVersion': 'local-rpc-stub',
                'net_version': '1',
                'eth_accounts': [],
                'eth_blockNumber': '0x1',
                'eth_getCode': '0x6000',
                'eth_getBlockByNumber': {
                    'number': '0x1', 'hash': '0x' + '01' * 32, 'extraData': '0x',
                },
            }
            payload = json.dumps({
                'jsonrpc': '2.0', 'id': request['id'],
                'result': results.get(method, '0x1'),
            }).encode()
            self.send_response(status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(payload)))
            if failed and server.retry_after is not None:
                self.send_header('Retry-After', server.retry_after)
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            pass

    class Server(ThreadingHTTPServer):
        def __init__(self):
            super().__init__(('127.0.0.1', 0), Handler)
            self.calls = []
            self.failures = failures
            self.fail_methods: Optional[Set[str]] = None
            self.failure_status = 429
            self.retry_after = retry_after
            self.url = 'http://127.0.0.1:{}'.format(self.server_port)

    server = Server()
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01))
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@contextmanager
def installed_limiter(install=True, **overrides):
    settings = {
        'RPC_REQUESTS_PER_SECOND': '100',
        'RPC_MAX_RETRIES': '2',
        'RPC_RETRY_BACKOFF_SECONDS': '0.01',
        'RPC_MAX_WAIT_SECONDS': '1',
    }
    settings.update({key: str(value) for key, value in overrides.items()})
    with patch.object(HTTPProvider, 'make_request', HTTPProvider.make_request):
        with patch.dict(os.environ, settings):
            yield install_rpc_rate_limit() if install else None


class RateLimiterTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.monotonic = patch('scripts.rpc_rate_limit.time.monotonic', self.clock.monotonic)
        self.sleep = patch('scripts.rpc_rate_limit.time.sleep', self.clock.sleep)
        self.monotonic.start()
        self.sleep.start()
        self.addCleanup(self.monotonic.stop)
        self.addCleanup(self.sleep.stop)

    def http_error(self, status=429, retry_after=None):
        response = Response()
        response.status_code = status
        if retry_after is not None:
            response.headers['Retry-After'] = retry_after
        return HTTPError('upstream error', response=response)

    def test_paces_calls_without_an_initial_burst(self):
        limiter = RpcRateLimiter(requests_per_second=2)
        starts = []
        for _ in range(4):
            limiter.call(lambda: starts.append(self.clock.now), 'eth_call')
        self.assertEqual(starts, [0.0, 0.5, 1.0, 1.5])

    def test_threads_share_one_budget(self):
        limiter = RpcRateLimiter(requests_per_second=4)
        starts = []
        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(
                lambda _: limiter.call(lambda: starts.append(self.clock.now), 'eth_call'),
                range(16),
            ))
        self.assertEqual(starts, [index / 4 for index in range(16)])

    def test_retries_429_with_exponential_backoff(self):
        limiter = RpcRateLimiter(requests_per_second=100, max_retries=2)
        starts = []

        def request():
            starts.append(self.clock.now)
            if len(starts) < 3:
                raise self.http_error()
            return {'result': 'ok'}

        self.assertEqual(limiter.call(request, 'eth_call'), {'result': 'ok'})
        self.assertEqual(starts, [0.0, 1.0, 3.0])

    def test_retries_stop_and_do_not_raise_value_error(self):
        limiter = RpcRateLimiter(requests_per_second=100, max_retries=2)
        calls = []

        def request():
            calls.append(self.clock.now)
            raise self.http_error()

        with self.assertRaises(RpcRateLimitError) as raised:
            limiter.call(request, 'eth_getCode')
        self.assertEqual(calls, [0.0, 1.0, 3.0])
        self.assertFalse(isinstance(raised.exception, ValueError))
        self.assertGreaterEqual(raised.exception.retry_after, 4)

    def test_retry_after_seconds_sets_a_shared_cooldown_without_long_sleep(self):
        limiter = RpcRateLimiter(max_wait_seconds=1)
        calls = []

        def request():
            calls.append(self.clock.now)
            raise self.http_error(retry_after='60')

        for _ in range(2):
            with self.assertRaises(RpcRateLimitError) as raised:
                limiter.call(request, 'eth_call')
            self.assertEqual(raised.exception.retry_after, 60)
        self.assertEqual(calls, [0.0])
        self.assertEqual(self.clock.now, 0.0)

    def test_retry_after_http_date(self):
        limiter = RpcRateLimiter()
        calls = []

        def request():
            calls.append(self.clock.now)
            if len(calls) == 1:
                raise self.http_error(retry_after=formatdate(1700000003, usegmt=True))
            return True

        with patch('scripts.rpc_rate_limit.time.time', return_value=1700000000):
            self.assertTrue(limiter.call(request, 'eth_call'))
        self.assertEqual(calls, [0.0, 3.0])

    def test_invalid_retry_after_uses_backoff(self):
        for header in ('invalid', 'NaN', 'Infinity', '-5'):
            with self.subTest(header=header):
                limiter = RpcRateLimiter(max_retries=0)
                with self.assertRaises(RpcRateLimitError) as raised:
                    limiter.call(
                        lambda: self._raise(self.http_error(retry_after=header)), 'eth_call',
                    )
                self.assertEqual(raised.exception.retry_after, 1)

    def test_non_429_http_error_is_not_retried(self):
        error = self.http_error(status=401)
        with self.assertRaises(HTTPError) as raised:
            RpcRateLimiter().call(lambda: self._raise(error), 'eth_call')
        self.assertIs(raised.exception, error)
        self.assertEqual(self.clock.now, 0.0)

    def test_http_error_without_response_is_not_changed(self):
        error = HTTPError('no response')
        with self.assertRaises(HTTPError) as raised:
            RpcRateLimiter().call(lambda: self._raise(error), 'eth_call')
        self.assertIs(raised.exception, error)

    def test_contract_errors_are_not_retried_or_rewritten(self):
        error = ValueError('execution reverted')
        with self.assertRaises(ValueError) as raised:
            RpcRateLimiter().call(lambda: self._raise(error), 'eth_call')
        self.assertIs(raised.exception, error)
        response = {'error': {'code': -32602, 'message': 'invalid params'}}
        self.assertIs(RpcRateLimiter().call(lambda: response, 'eth_call'), response)

    def test_transactions_are_not_automatically_retried(self):
        calls = []

        def request():
            calls.append(self.clock.now)
            raise self.http_error()

        with self.assertRaises(RpcRateLimitError):
            RpcRateLimiter().call(request, 'eth_sendRawTransaction')
        self.assertEqual(calls, [0.0])

    def test_pacing_does_not_exceed_the_wait_budget(self):
        limiter = RpcRateLimiter(requests_per_second=0.1, max_wait_seconds=1)
        limiter.call(lambda: True, 'eth_call')
        with self.assertRaises(RpcRateLimitError) as raised:
            limiter.call(lambda: self.fail('request should not be sent'), 'eth_call')
        self.assertEqual(raised.exception.retry_after, 10)
        self.assertEqual(self.clock.now, 0.0)

    def test_lock_wait_is_bounded(self):
        limiter = RpcRateLimiter(max_wait_seconds=0.01)
        with limiter._lock:
            with self.assertRaises(RpcRateLimitError):
                limiter.call(lambda: self.fail('request should not be sent'), 'eth_call')

    def test_pacing_oversleep_does_not_dispatch_after_the_deadline(self):
        limiter = RpcRateLimiter(requests_per_second=1, max_wait_seconds=1.5)
        starts = []
        limiter.call(lambda: starts.append(self.clock.now), 'eth_call')
        with patch('scripts.rpc_rate_limit.time.sleep', side_effect=lambda delay: self.clock.sleep(delay + 1.5)):
            with self.assertRaises(RpcRateLimitError):
                limiter.call(lambda: starts.append(self.clock.now), 'eth_call')
        self.assertEqual(starts, [0.0])
        self.assertEqual(self.clock.now, 2.5)
        limiter.call(lambda: starts.append(self.clock.now), 'eth_call')
        self.assertEqual(starts, [0.0, 2.5])

    def test_backoff_oversleep_does_not_retry_after_the_deadline(self):
        limiter = RpcRateLimiter(max_wait_seconds=1.5)
        starts = []

        def request():
            starts.append(self.clock.now)
            if len(starts) == 1:
                raise self.http_error()
            return True

        with patch('scripts.rpc_rate_limit.time.sleep', side_effect=lambda delay: self.clock.sleep(delay + 2)):
            with self.assertRaises(RpcRateLimitError):
                limiter.call(request, 'eth_call')
        self.assertEqual(starts, [0.0])
        self.assertEqual(self.clock.now, 3.0)

    def test_expired_lock_admission_does_not_dispatch(self):
        limiter = RpcRateLimiter(max_wait_seconds=1.5)

        def acquire(timeout):
            self.clock.sleep(2)
            return True

        with patch.object(limiter, '_lock') as lock:
            lock.acquire.side_effect = acquire
            with self.assertRaises(RpcRateLimitError):
                limiter.call(lambda: self.fail('request should not be sent'), 'eth_call')
            lock.release.assert_called_once_with()

    def test_invalid_settings_fail_fast(self):
        for name in ('requests_per_second', 'backoff_seconds', 'max_wait_seconds'):
            for value in (0, -1, float('nan'), float('inf')):
                with self.subTest(name=name, value=value):
                    with self.assertRaises(ValueError):
                        RpcRateLimiter(**{name: value})
        for value in (-1, 0.5):
            with self.subTest(max_retries=value):
                with self.assertRaises(ValueError):
                    RpcRateLimiter(max_retries=value)

    @staticmethod
    def _raise(error):
        raise error


class TransportTests(unittest.TestCase):
    def test_provider_retries_are_paced_and_bounded(self):
        with rpc_stub(failures=100) as server, installed_limiter():
            web3 = Web3(HTTPProvider(server.url))
            with self.assertRaises(RpcRateLimitError):
                web3.eth.blockNumber
            self.assertEqual(len(server.calls), 3)
            starts = [call[1] for call in server.calls]
            self.assertGreaterEqual(starts[1] - starts[0], 0.009)
            self.assertGreaterEqual(starts[2] - starts[1], 0.019)

    def test_real_transport_recovers_after_429(self):
        with rpc_stub(failures=1) as server, installed_limiter():
            self.assertEqual(Web3(HTTPProvider(server.url)).eth.blockNumber, 1)
            self.assertEqual([call[2] for call in server.calls], [429, 200])

    def test_web3_internal_non_429_retries_each_consume_a_slot(self):
        with rpc_stub(failures=4) as server, installed_limiter(RPC_REQUESTS_PER_SECOND=20):
            server.failure_status = 503
            self.assertEqual(Web3(HTTPProvider(server.url)).eth.blockNumber, 1)
            self.assertEqual([call[2] for call in server.calls], [503] * 4 + [200])
            starts = [call[1] for call in server.calls]
            self.assertTrue(all(b - a >= 0.04 for a, b in zip(starts, starts[1:])))

    def test_web3_does_not_retry_transaction_submission_after_429(self):
        with rpc_stub(failures=100) as server, installed_limiter():
            web3 = Web3(HTTPProvider(server.url))
            with self.assertRaises(RpcRateLimitError):
                web3.manager.request_blocking('eth_sendRawTransaction', ['0xdeadbeef'])
            self.assertEqual(len(server.calls), 1)

    def test_multiple_providers_and_startup_probes_share_the_limit(self):
        with rpc_stub() as server, installed_limiter(RPC_REQUESTS_PER_SECOND=20):
            providers = [HTTPProvider(server.url) for _ in range(2)]
            self.assertTrue(providers[0].isConnected())
            with ThreadPoolExecutor(max_workers=4) as executor:
                list(executor.map(
                    lambda index: providers[index % 2].make_request('eth_blockNumber', []),
                    range(4),
                ))
            starts = [call[1] for call in server.calls]
            self.assertEqual(len(starts), 5)
            self.assertTrue(all(b - a >= 0.045 for a, b in zip(starts, starts[1:])))

    def test_installation_is_idempotent(self):
        with installed_limiter() as limiter:
            self.assertIs(install_rpc_rate_limit(), limiter)

    def test_environment_configuration(self):
        with installed_limiter(RPC_REQUESTS_PER_SECOND=2.5, RPC_MAX_RETRIES=0) as limiter:
            self.assertEqual(limiter.interval, 0.4)
            self.assertEqual(limiter.max_retries, 0)
        with patch.dict(os.environ, {'RPC_REQUESTS_PER_SECOND': 'NaN'}):
            with self.assertRaises(ValueError):
                install_rpc_rate_limit()


class MetricsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import brownie

        project = brownie.project.load(name='MetricsRateLimitTests')
        with patch.dict(brownie.__dict__, {'interface': project.interface}):
            try:
                cls.metrics = importlib.import_module('scripts.metrics')
            finally:
                project.close()

    def test_initialization_retries_after_rpc_throttle(self):
        with patch.object(self.metrics, 'update_metrics', side_effect=[RpcRateLimitError(60), None]) as update:
            with patch('scripts.metrics.time.sleep') as sleep:
                self.metrics._run_metrics()
        self.assertEqual(update.call_count, 2)
        sleep.assert_called_once_with(60)

    def test_initialization_keeps_the_metrics_sleep_interval(self):
        with patch.dict(os.environ, {'METRICS_SLEEP_SEC': '15'}):
            with patch.object(self.metrics, 'update_metrics', side_effect=[RpcRateLimitError(1), None]):
                with patch('scripts.metrics.time.sleep') as sleep:
                    self.metrics._run_metrics()
        sleep.assert_called_once_with(15)

    def test_metrics_thread_uses_the_guarded_target(self):
        with patch('scripts.metrics.threading.Thread') as thread:
            self.metrics.run()
        self.assertIs(thread.call_args.kwargs['target'], self.metrics._run_metrics)
        thread.return_value.start.assert_called_once_with()


class AppTests(unittest.TestCase):
    def test_startup_is_paced_and_node_throttling_returns_safe_503(self):
        import brownie
        from brownie._config import CONFIG
        from brownie.network import web3

        with rpc_stub() as server, installed_limiter(
            install=False, RPC_REQUESTS_PER_SECOND=20, RPC_MAX_WAIT_SECONDS=0.1,
        ):
            network = {
                'id': 'rpc-limit-test', 'name': 'Local rate-limit test',
                'chainid': 1, 'host': server.url,
            }
            sys.modules.pop('app', None)
            with patch.dict(CONFIG.networks, {'rpc-limit-test': network}):
                with patch.dict(brownie.__dict__, {'interface': None}):
                    with patch.dict(os.environ, {'NETWORK': 'rpc-limit-test', 'RUN_METRICS': '0'}):
                        module = importlib.import_module('app')
                        try:
                            self.assertEqual(server.calls[0][0], 'web3_clientVersion')
                            self.assertIsNotNone(getattr(
                                HTTPProvider.make_request, '_rpc_rate_limiter', None,
                            ))
                            self.assertGreaterEqual(
                                server.calls[1][1] - server.calls[0][1], 0.04,
                            )
                            server.failures = 100
                            server.fail_methods = {'eth_getCode'}
                            server.retry_after = '60'
                            client = module.app.test_client()
                            response = client.get('/price/0x1f9840a85d5af5bf1d1762f925bdaddc4201f984')
                            self.assertEqual(response.status_code, 503)
                            self.assertEqual(response.headers['Retry-After'], '60')
                            self.assertIn('error', response.get_json())
                            self.assertNotIn(server.url, response.get_data(as_text=True))
                            self.assertEqual(server.calls[-1][0], 'eth_getCode')
                            calls = len(server.calls)
                            again = client.get('/price/0x1f9840a85d5af5bf1d1762f925bdaddc4201f984')
                            self.assertEqual(again.status_code, 503)
                            self.assertEqual(len(server.calls), calls)
                            with patch.object(module, 'price_unknown_token', return_value=123.45):
                                success = client.get('/price/0x1f9840a85d5af5bf1d1762f925bdaddc4201f984')
                            self.assertEqual(success.status_code, 200)
                            self.assertEqual(success.get_data(as_text=True), '123.45')
                        finally:
                            module.p.close()
                            sys.modules.pop('app', None)
                            web3.disconnect()
                            CONFIG.clear_active()


if __name__ == '__main__':
    unittest.main()

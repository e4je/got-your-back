"""Regression tests for the windowed-exe OAuth crash.

The GUI exe has no console: the core must not spawn the
paste-the-code process, and sys.stdout/stderr=None must not crash.
"""
import os
import sys
import types
import unittest
from unittest import mock

import gyb


class FakeProcess:
    instances = []

    def __init__(self, target=None, args=()):
        self.target = target
        self.args = args
        self.started = False
        self.terminated = False
        FakeProcess.instances.append(self)

    def start(self):
        self.started = True
        d = self.args[0]
        if self.target is gyb._wait_for_http_client:
            d['redirect_uri'] = 'http://localhost:8080/'
            d['code'] = 'http://localhost:8080/?code=abc123'

    def is_alive(self):
        # HTTP callback already delivered; console input (if spawned)
        # is considered finished too.
        return False

    def terminate(self):
        self.terminated = True


class FakeManager:
    def dict(self):
        return {}


def make_flow():
    flow = object.__new__(gyb.ShortURLFlow)
    flow.oauth2session = types.SimpleNamespace(redirect_uri=None)
    flow.authorization_url = lambda **kw: ('https://example.invalid/auth', 'state')
    flow.fetch_token = mock.Mock()
    return flow


class ConsoleAuthTest(unittest.TestCase):
    def setUp(self):
        FakeProcess.instances = []

    def run_flow(self, env):
        flow = make_flow()
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(gyb.multiprocessing, 'Manager', FakeManager), \
                mock.patch.object(gyb.multiprocessing, 'Process', FakeProcess), \
                mock.patch.object(gyb.ShortURLFlow, 'credentials',
                                  new_callable=mock.PropertyMock,
                                  return_value='creds'):
            result = flow.run_dual(use_console_flow=True)
        return flow, result

    def test_no_console_env_spawns_only_http_process(self):
        flow, result = self.run_flow({'GYB_NO_CONSOLE_AUTH': '1'})
        self.assertEqual(result, 'creds')
        targets = [p.target for p in FakeProcess.instances]
        self.assertEqual(targets, [gyb._wait_for_http_client])
        flow.fetch_token.assert_called_once_with(code='abc123')

    def test_stdin_none_means_no_console(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(sys, 'stdin', None):
            self.assertFalse(gyb._console_auth_available())

    def test_env_flag_disables_console(self):
        with mock.patch.dict(os.environ, {'GYB_NO_CONSOLE_AUTH': '1'}):
            self.assertFalse(gyb._console_auth_available())

    def test_tty_stdin_keeps_dual_flow(self):
        fake_stdin = mock.Mock()
        fake_stdin.isatty.return_value = True
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(sys, 'stdin', fake_stdin):
            self.assertTrue(gyb._console_auth_available())
        flow, result = self.run_flow({})
        # run_flow inherits the real stdin of the test runner, which may
        # not be a tty; only assert the http path completed either way.
        self.assertEqual(result, 'creds')
        self.assertIn(gyb._wait_for_http_client,
                      [p.target for p in FakeProcess.instances])

    def test_wait_for_user_input_without_console_exits_quietly(self):
        d = {}
        with mock.patch('builtins.open', side_effect=OSError(6, 'invalid handle')):
            gyb._wait_for_user_input(d)  # must not raise
        self.assertNotIn('code', d)


class StdStreamsTest(unittest.TestCase):
    def test_none_streams_replaced_with_writable_devnull(self):
        import gyb_gui
        old_out, old_err = sys.stdout, sys.stderr
        try:
            sys.stdout = None
            sys.stderr = None
            gyb_gui.ensure_std_streams()
            self.assertIsNotNone(sys.stdout)
            self.assertIsNotNone(sys.stderr)
            sys.stdout.write('ok\n')
            sys.stderr.write('ok\n')
        finally:
            for stream in (sys.stdout, sys.stderr):
                if stream not in (None, old_out, old_err):
                    stream.close()
            sys.stdout, sys.stderr = old_out, old_err


if __name__ == '__main__':
    unittest.main()

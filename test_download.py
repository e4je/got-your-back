"""Offline export tests: real request types, quota logic, files and SQLite."""
import base64
import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout, redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

from googleapiclient.errors import HttpError
from googleapiclient.http import BatchHttpRequest, HttpRequest
import httplib2

import gyb
import gyb_gui_logic as gui
from test_quota import FakeClock


def http_error(code, reason, wait=0):
    return HttpError(httplib2.Response({'status': str(code), 'retry-after': str(wait)}),
                     json.dumps({'error': {'errors': [{'reason': reason}]}}).encode())


class TestDownload(unittest.TestCase):
    def setUp(self):
        ctx = ExitStack()
        self.addCleanup(ctx.close)
        self.log = ctx.enter_context(redirect_stdout(io.StringIO()))
        ctx.enter_context(redirect_stderr(io.StringIO()))
        self.folder = Path(ctx.enter_context(tempfile.TemporaryDirectory()))
        self.clock = FakeClock()
        self.limiter = gyb.QuotaLimiter('custom', 300, 80, self.clock.time,
                                         self.clock.sleep)
        self.client = Mock()
        self.client.new_batch_http_request.side_effect = self.batch
        self.client.users().messages().get.side_effect = self.request
        self.conn = sqlite3.connect(self.folder / 'test.sqlite')
        ctx.callback(self.conn.close)
        gyb.initializeDB(self.conn, 'user@example.com')
        gyb.ensure_checksums(self.conn)
        opts = gyb.SetupOptionParser(['--email', 'user@example.com', '--action',
                                      'backup', '--local-folder', str(self.folder)])
        opts.batch_size = 10
        ctx.enter_context(patch.multiple(gyb, create=True, gmail=self.client,
                          sqlconn=self.conn, sqlcur=self.conn.cursor(), options=opts,
                          _quota_limiter=self.limiter))
        ctx.enter_context(patch.object(gyb.time, 'sleep', self.clock.sleep))
        self.events = []
        self.errors = {}
        self.sizes = {}
        self.failed = set()

    def request(self, **kwargs):
        return HttpRequest(None, None, 'https://example.invalid/?format=' + kwargs['format'],
                           methodId='gmail.users.messages.get')

    def batch(self):
        batch = BatchHttpRequest(batch_uri='https://example.invalid/batch')

        def execute():
            self.events.append((self.clock.time(), list(batch._order)))
            for uid in batch._order:
                callback = batch._callbacks[uid]
                outcome = self.errors.pop(uid, None)
                if outcome == 'missing':
                    continue
                if outcome:
                    callback(uid, None, outcome)
                else:
                    callback(uid, {'id': uid, 'internalDate': '1700000000000',
                                   'sizeEstimate': self.sizes.get(uid, 1),
                                   'raw': base64.urlsafe_b64encode(b'Subject: test\r\n\r\nBody')}, None)
        batch.execute = execute
        return batch

    def download(self, ids):
        gyb.download_messages(list(ids), 'backup', self.failed)

    def test_small_budget_and_smoothing(self):
        self.download('abcdefghi')
        self.assertEqual(self.events, [(1000, list('abcd')), (1060, list('efgh')),
                                       (1120, ['i'])])
        self.assertEqual(self.limiter.total_units, 540)
        self.limiter.acquire(60)
        self.assertEqual(self.clock.time(), 1135)

    def test_retry_only_missing_and_throttled(self):
        self.errors = {'a': 'missing', 'b': http_error(429, 'rateLimitExceeded', 75),
                       'c': http_error(404, 'notFound')}
        self.download('abcd')
        self.assertEqual(self.events, [(1000, list('abcd')), (1075, ['a', 'b'])])
        self.assertEqual(self.failed, set())  # 404 = deleted, skipped not failed
        self.assertEqual(self.limiter.total_units, 360)
        self.assertIn('backed up 1 of 4', self.log.getvalue())
        self.assertIn('backed up 3 of 4', self.log.getvalue())
        self.assertNotIn('backed up 4 of 4', self.log.getvalue())

    def test_whole_request_wait(self):
        req = self.request(format='raw')
        req.execute = Mock(side_effect=[http_error(503, 'backendError', 70), 'ok'])
        self.assertEqual(gyb.callGAPI(req, None), 'ok')
        self.assertEqual(self.clock.time(), 1070)
        self.assertEqual(self.limiter.total_calls, 2)

    def test_daily_stop_commits_peers(self):
        self.errors = {'a': http_error(403, 'dailyLimitExceeded')}
        with self.assertRaises(SystemExit) as stop:
            self.download('abcde')
        self.assertEqual(stop.exception.code, 21)
        self.assertEqual(len(self.events), 1)
        self.assertFalse(self.conn.in_transaction)
        self.assertEqual(self.conn.execute('SELECT count(*) FROM messages').fetchone()[0], 3)

    def test_size_limit_keeps_oversize_alone(self):
        gyb.options.memory_limit = 1
        self.sizes['b'] = 2**22
        self.download('abcd')
        self.assertEqual([ids for _, ids in self.events],
                         [list('abcd'), ['a'], ['b'], ['c', 'd']])

    def test_empty_and_same_length_corruption_repaired(self):
        def present():
            return gyb.message_is_backed_up('a', self.conn.cursor(), self.conn, self.folder)
        self.download('a')
        dest, = self.folder.rglob('*.eml')
        self.assertTrue(present())
        for data in (b'', b'x' * dest.stat().st_size):
            dest.write_bytes(data)
            self.assertFalse(present())
            self.download('a')
            self.assertTrue(present())
        self.assertEqual(self.conn.execute('SELECT count(*) FROM messages').fetchone()[0], 1)

    def test_local_write_error_not_retried_as_network_failure(self):
        with patch('gyb.os.replace', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.download('a')
        self.assertEqual(len(self.events), 1)
        self.assertFalse(list(self.folder.rglob('*.part')))
        self.assertEqual(self.conn.execute('SELECT count(*) FROM messages').fetchone()[0], 0)

    def test_gui_args_reach_real_parser(self):
        settings = gui.GuiSettings(email='user@example.com', local_folder=str(self.folder))
        for action in ('count', 'backup', 'authorize'):
            args = gyb.SetupOptionParser(gui.build_core_args(settings, action, self.folder))
            if action != 'authorize':
                self.assertEqual(args.gmail_search, '-is:chat')
                self.assertTrue(args.spamtrash)
            if action == 'backup':
                self.assertEqual(args.batch_size, 1)
        # Legacy saved batch sizing is ignored: always one message per request.
        legacy = gui.GuiSettings.from_dict(
            {**settings.to_dict(), 'batch_mb': 16})
        args = gyb.SetupOptionParser(gui.build_core_args(
            legacy, 'backup', self.folder))
        self.assertEqual(args.batch_size, 1)
        self.assertFalse(args.memory_limit)
        settings.quota_profile = 'custom'
        settings.quota_units_per_minute = 60
        with self.assertRaises(SystemExit):
            gyb.SetupOptionParser(gui.build_core_args(settings, 'backup', self.folder))

    def test_lock_released_after_error(self):
        key = str(self.folder)
        with self.assertRaises(SystemExit):
            with gyb.export_lock(key), gyb.export_lock(key):
                self.fail('second lock succeeded')
        with gyb.export_lock(key):
            pass

    def test_operator_refresh_in_memory(self):
        with patch.object(gyb, '_run_oauth_flow') as login:
            source = gyb.getCloudCredentials(None, renewable=True)
            self.assertIs(source, login.return_value)
            self.assertEqual(login.call_args.args[3], 'offline')
            self.assertTrue(login.call_args.kwargs['consent'])
            source.refresh_token = None
            with self.assertRaises(SystemExit):
                gyb.getCloudCredentials(None, renewable=True)

    def test_gui_export_and_resume_with_corrupted_message(self):
        settings = gui.GuiSettings(email='user@example.com', local_folder=str(self.folder),
                                   mode=gui.MODE_SERVICE_ACCOUNT)
        args = gui.build_core_args(settings, 'backup', self.folder)
        listing = self.client.users().messages().list.return_value
        listing.methodId = 'gmail.users.messages.list'
        listing.execute.return_value = {'messages': [{'id': 'a'}, {'id': 'b'}, {'id': 'b'}]}
        with patch.object(gyb, 'doGYBCheckForUpdates'), \
             patch.object(gyb, 'buildGAPIServiceObject', return_value=self.client), \
             patch.object(gyb, 'get_quota_limiter', return_value=self.limiter):
            for run in range(2):
                gyb.main(args)
                if run == 0:
                    damaged, = self.folder.rglob('a.eml')
                    damaged.write_bytes(b'')
        self.assertEqual([ids for _, ids in self.events], [['a'], ['b'], ['a']])
        self.assertGreater(damaged.stat().st_size, 0)
        self.assertIn('GYB already has a backup of 1 messages', self.log.getvalue())
        with sqlite3.connect(self.folder / 'msg-db.sqlite') as db:
            self.assertEqual(db.execute('select count(*) from messages').fetchone()[0], 2)
            self.assertEqual(db.execute('pragma integrity_check').fetchone()[0], 'ok')
        db.close()

    def test_expired_source_renews_before_signing(self):
        from datetime import datetime, timedelta
        from google.oauth2.credentials import Credentials
        from google.auth import impersonated_credentials as delegated
        source = Credentials(token=None, refresh_token='mock', client_id='mock',
                             client_secret='mock', token_uri='https://example.invalid')
        def renew(creds, request):
            creds.token = 'renewed'
        with patch.object(Credentials, 'refresh', new=renew), \
             patch.object(delegated, '_sign_jwt_request', return_value='mock') as sign, \
             patch.object(delegated._client, 'jwt_grant',
                          return_value=('mock', datetime.now() + timedelta(hours=1), {})):
            cred = delegated.Credentials(source, 'backup@example.iam.gserviceaccount.com',
                                         ['https://www.googleapis.com/auth/gmail.readonly'],
                                         subject='user@example.com')
            cred.refresh(Mock())
            self.assertIn('Bearer renewed', sign.call_args.kwargs['headers'].values())

    def test_permission_failure_stops_after_current_batch(self):
        self.errors = {'a': http_error(403, 'insufficientPermissions')}
        with self.assertRaisesRegex(SystemExit, 'Access denied'):
            self.download('abcdef')
        self.assertEqual(len(self.events), 1)
        self.assertIn('backed up 3 of 6', self.log.getvalue())

    def test_retry_limit_cannot_report_success(self):
        self.errors = {'a': http_error(429, 'rateLimitExceeded', 3600)}
        with self.assertRaises(SystemExit) as stop:
            self.download('a')
        self.assertEqual(stop.exception.code, 20)
        self.assertEqual(len(self.events), 1)
        self.assertIn('"failed": 1', self.log.getvalue())

    def test_refresh_does_not_redownload(self):
        self.download('a')
        self.conn.execute('CREATE TEMP TABLE current_labels (label TEXT)')
        gyb.download_messages(['a'], 'refresh', self.failed)
        self.assertEqual(self.limiter.total_units, 80)
        self.assertIn('refreshed 1 of 1', self.log.getvalue())
        self.assertEqual(self.conn.execute('select count(*) from messages').fetchone()[0], 1)

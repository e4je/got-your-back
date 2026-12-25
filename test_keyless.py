import contextlib
import io
import unittest
from unittest.mock import patch, Mock

import gyb
import httplib2


class KeylessTests(unittest.TestCase):
    account = 'backup@example-project.iam.gserviceaccount.com'

    def parse(self, action, *extra):
        return gyb.SetupOptionParser(['--email', 'user@example.com',
                                      '--action', action, *extra])

    def test_proxy(self):
        with patch.dict('os.environ', {'https_proxy': 'http://localhost:8888'}):
            self.assertTrue(httplib2.proxy_info_from_environment('https').isgood())

    def test_private_callback(self):
        handler = object.__new__(gyb.PrivateCallbackHandler)
        handler.requestline = 'GET /?code=test HTTP/1.1'
        with contextlib.redirect_stderr(io.StringIO()) as stream:
            handler.log_request(200, 91)
        self.assertEqual(stream.getvalue(), '')

    def test_limits(self):
        self.assertFalse(self.parse('count').service_account)
        self.assertTrue(self.parse('backup', '--service-account').service_account)
        with contextlib.redirect_stderr(io.StringIO()):
            for action in ('restore', 'purge', 'delete-projects'):
                with self.assertRaises(SystemExit):
                    self.parse(action, '--impersonate-service-account', self.account)

    def test_readonly(self):
        for action in ('backup', 'count'):
            args = self.parse(action, '--impersonate-service-account', self.account)
            self.assertTrue(args.service_account)
            with patch.object(gyb, 'options', args, create=True), \
                 patch.object(gyb, 'getCloudCredentials'), \
                 patch('google.auth.impersonated_credentials.Credentials') as creds, \
                 patch.object(gyb, 'build'), patch.object(gyb, '_createHttpObj'):
                gyb.buildGAPIServiceObject('gmail')
                self.assertEqual(creds.call_args.kwargs['subject'], args.email)
                self.assertEqual(creds.call_args.kwargs['target_principal'], self.account)
                self.assertEqual(creds.call_args.kwargs['target_scopes'],
                                 ['https://www.googleapis.com/auth/gmail.readonly'])

    def test_no_key(self):
        args = self.parse('create-project', '--keyless-project')
        iam = Mock()
        with patch.object(gyb, 'options', args, create=True), \
             patch.object(gyb, 'getCRMService', return_value=(Mock(), Mock())), \
             patch.object(gyb, 'build', return_value=iam), patch('time.sleep'), \
             patch('os.path.exists', return_value=False), \
             patch.object(gyb, 'callGAPI', side_effect=[
                 {'name':'op'}, {'done':True}, {}, {}, {},
                 {'email':self.account, 'oauth2ClientId':'123'}]) as api:
            gyb.doCreateProject()
            iam.projects().serviceAccounts().keys.assert_not_called()
            self.assertEqual([c.kwargs['name'].split('/')[-1] for c in
                              api.call_args_list if c.args[1]=='enable'],
                             ['iam.googleapis.com','iamcredentials.googleapis.com',
                              'gmail.googleapis.com'])

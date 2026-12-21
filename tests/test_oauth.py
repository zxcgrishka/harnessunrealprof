import copy
import unittest
from unittest.mock import patch

from unreal_harness.providers import oauth

CONFIG = {'device_endpoint': 'https://id.example/device', 'token_endpoint': 'https://id.example/token',
          'client_id': 'registered', 'api_endpoint': 'https://api.example/v1', 'models': ['allowed']}


class OAuthTests(unittest.TestCase):
    def setUp(self):
        self.state = {}
        def vault(state=None):
            if state is None:
                return copy.deepcopy(self.state)
            self.state = copy.deepcopy(state)
        self.patch = patch.object(oauth, '_vault', side_effect=vault)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def account(self, expiry=1000):
        self.state['work'] = {'provider': CONFIG, 'tokens': {'access_token': 'secret', 'refresh_token': 'refresh', 'expires_at': expiry}}

    def test_binding_precedes_network(self):
        self.account()
        with patch.object(oauth, '_post') as post:
            for endpoint, model in [('https://other.example/v1', 'allowed'), (CONFIG['api_endpoint'], 'other')]:
                with self.assertRaises(oauth.OAuthError):
                    oauth.account_token('work', endpoint, model)
            post.assert_not_called()

    def test_refresh_rotation(self):
        self.account()
        with patch.object(oauth, '_post', return_value={'access_token': 'new', 'refresh_token': 'rotated', 'token_type': 'Bearer', 'expires_in': 3600}):
            self.assertEqual(oauth.account_token('work', CONFIG['api_endpoint'], 'allowed'), 'new')
        self.assertEqual(self.state['work']['tokens']['refresh_token'], 'rotated')
        self.assertNotIn('access_token', oauth.accounts()[0])

    def test_revocation_invalidates_local_account(self):
        self.account()
        with patch.object(oauth, '_post', return_value={'error': 'invalid_grant'}), self.assertRaises(oauth.OAuthError):
            oauth.account_token('work', CONFIG['api_endpoint'], 'allowed')
        self.assertNotIn('work', self.state)

    def test_slow_down_increases_poll_interval(self):
        sleeps = []
        device = {'device_code': 'private', 'user_code': 'public', 'verification_uri': 'https://id.example/verify', 'expires_in': 100, 'interval': 5}
        token = {'access_token': 'a', 'token_type': 'Bearer', 'expires_in': 3600}
        with patch.object(oauth, '_post', side_effect=[device, {'error': 'slow_down'}, {'error': 'authorization_pending'}, token]):
            oauth.login('work', CONFIG, display=lambda s: None, sleep=sleeps.append, clock=lambda: 0)
        self.assertEqual(sleeps, [5, 10, 10])

    def test_logout_deletes_before_revoke_network_failure(self):
        self.account()
        self.state['work']['provider'] = dict(CONFIG, revoke_endpoint='https://id.example/revoke')
        with patch.object(oauth, '_post', side_effect=OSError), self.assertRaises(OSError):
            oauth.logout('work')
        self.assertFalse(self.state)

    def test_insecure_provider_rejected(self):
        with self.assertRaises(oauth.OAuthError):
            oauth.provider_config(dict(CONFIG, token_endpoint='http://id.example/token'))

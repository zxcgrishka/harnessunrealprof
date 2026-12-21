"""Explicit provider device authorization and OS-protected account lifecycle."""
import argparse
import base64
import ctypes
import json
import os
import re
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class OAuthError(RuntimeError):
    pass


def _https(value):
    if not isinstance(value, str):
        raise OAuthError('Provider endpoint must be a URL')
    url = urlsplit(value)
    if url.scheme != 'https' or not url.hostname or url.username or url.password or url.fragment:
        raise OAuthError('Provider endpoint must be explicit HTTPS without embedded credentials')
    return value.rstrip('/')


def provider_config(config):
    required = {'device_endpoint', 'token_endpoint', 'client_id', 'api_endpoint', 'models'}
    if not isinstance(config, dict) or required - config.keys() or set(config) - required - {'scope', 'resource', 'revoke_endpoint'}:
        raise OAuthError('Provider configuration needs device/token endpoints, client_id, api_endpoint and allowed models')
    result = dict(config)
    for key in ('device_endpoint', 'token_endpoint', 'api_endpoint', 'revoke_endpoint'):
        if key in result:
            result[key] = _https(result[key])
    if not isinstance(result['client_id'], str) or not result['client_id']:
        raise OAuthError('Provider requires a registered public client_id')
    if not isinstance(result['models'], list) or not result['models'] or any(not isinstance(m, str) or not m for m in result['models']):
        raise OAuthError('Provider requires exact allowed model IDs')
    for key in ('scope', 'resource'):
        if key in result and not isinstance(result[key], str):
            raise OAuthError('Invalid provider ' + key)
    return result


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise OAuthError('OAuth endpoint redirects are disabled')


def _post(url, fields, *, empty_ok=False):
    request = Request(_https(url), data=urlencode(fields).encode(),
                      headers={'Content-Type': 'application/x-www-form-urlencoded', 'Accept': 'application/json'}, method='POST')
    try:
        response = build_opener(NoRedirect()).open(request, timeout=20)
    except HTTPError as exc:
        if exc.code not in (400, 401):
            raise OAuthError('OAuth HTTP failure ' + str(exc.code)) from None
        response = exc
    with response:
        raw = response.read(65537)
    if len(raw) > 65536:
        raise OAuthError('OAuth response is too large')
    if not raw and empty_ok:
        return {}
    try:
        result = json.loads(raw)
    except (ValueError, UnicodeError):
        raise OAuthError('OAuth response is invalid JSON') from None
    if not isinstance(result, dict):
        raise OAuthError('OAuth response is not an object')
    return result


def _dpapi(raw, decrypt=False):
    from ctypes import wintypes
    class Blob(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]
    buffer = ctypes.create_string_buffer(raw)
    source = Blob(len(raw), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output = Blob()
    fn = ctypes.windll.crypt32.CryptUnprotectData if decrypt else ctypes.windll.crypt32.CryptProtectData
    if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
        raise OAuthError('OS credential encryption failed')
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        free = ctypes.windll.kernel32.LocalFree
        free.argtypes = [wintypes.HLOCAL]
        free.restype = wintypes.HLOCAL
        free(output.data)


def _vault(state=None):
    """No plaintext fallback. Windows DPAPI or an explicitly supported OS keyring."""
    if os.name == 'nt':
        path = Path(os.environ.get('LOCALAPPDATA', Path.home())) / 'UnrealHarness/oauth.dpapi'
        if state is None:
            return json.loads(_dpapi(base64.b64decode(path.read_bytes()), True)) if path.exists() else {}
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix('.tmp')
        temporary.write_bytes(base64.b64encode(_dpapi(json.dumps(state).encode())))
        temporary.replace(path)
        return None
    try:
        import keyring
    except ImportError:
        raise OAuthError('Install keyring with an OS credential store for OAuth accounts') from None
    backend = keyring.get_keyring()
    if not type(backend).__module__.startswith(('keyring.backends.SecretService', 'keyring.backends.macOS', 'keyring.backends.Windows')):
        raise OAuthError('OAuth requires a supported OS credential store')
    if state is None:
        return json.loads(keyring.get_password('unreal-harness', 'oauth-accounts') or '{}')
    keyring.set_password('unreal-harness', 'oauth-accounts', json.dumps(state))
    return None


def _tokens(result, previous=None):
    if result.get('error'):
        raise OAuthError('OAuth authorization failed (' + str(result['error']) + ')')
    if str(result.get('token_type', '')).casefold() != 'bearer' or not isinstance(result.get('access_token'), str) or not result['access_token']:
        raise OAuthError('Provider did not return a Bearer access token')
    expires = result.get('expires_in')
    if type(expires) not in (int, float) or not 0 < expires <= 31536000:
        raise OAuthError('Provider must return a bounded positive token lifetime')
    value = {'access_token': result['access_token'], 'expires_at': time.time() + expires}
    refresh = result.get('refresh_token', (previous or {}).get('refresh_token'))
    if refresh:
        if not isinstance(refresh, str):
            raise OAuthError('Invalid refresh token')
        value['refresh_token'] = refresh
    return value


def login(account, config, *, display=print, sleep=time.sleep, clock=time.monotonic):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,80}', account):
        raise OAuthError('Account alias must use 1-80 letters, digits, underscores or hyphens')
    config = provider_config(config)
    state = _vault()
    if account in state:
        raise OAuthError('Account alias already exists. Logout or choose another alias')
    fields = {'client_id': config['client_id']}
    fields.update({k: config[k] for k in ('scope', 'resource') if k in config})
    device = _post(config['device_endpoint'], fields)
    expiry, interval = device.get('expires_in'), device.get('interval', 5)
    if not all(isinstance(device.get(k), str) and device[k] for k in ('device_code', 'user_code', 'verification_uri')):
        raise OAuthError('Invalid device authorization response')
    if type(expiry) not in (int, float) or not 0 < expiry <= 3600 or type(interval) not in (int, float) or not 0 < interval <= 60:
        raise OAuthError('Invalid device authorization timeout')
    verification = _https(device['verification_uri'])
    display('Open ' + verification + ' and enter code ' + device['user_code'])
    deadline = clock() + expiry
    while clock() + interval < deadline:
        sleep(interval)
        try:
            result = _post(config['token_endpoint'], {'client_id': config['client_id'], 'device_code': device['device_code'],
                           'grant_type': 'urn:ietf:params:oauth:grant-type:device_code'})
        except TimeoutError:
            interval *= 2
            continue
        error = result.get('error')
        if error == 'authorization_pending':
            continue
        if error == 'slow_down':
            interval += 5
            continue
        token = _tokens(result)
        state = _vault()
        if account in state:
            raise OAuthError('Account alias was created during login')
        state[account] = {'provider': config, 'tokens': token}
        _vault(state)
        return account
    raise OAuthError('Device authorization expired')


def account_token(account, endpoint, model, force_refresh=False):
    state = _vault()
    if account not in state:
        raise OAuthError('Unknown OAuth account alias')
    record = state[account]
    config = provider_config(record['provider'])
    if _https(endpoint) != config['api_endpoint'] or model not in config['models']:
        raise OAuthError('OAuth account does not authorize this API endpoint and model')
    tokens = record['tokens']
    if force_refresh or tokens['expires_at'] <= time.time() + 30:
        if not tokens.get('refresh_token'):
            raise OAuthError('OAuth account expired. Login again')
        result = _post(config['token_endpoint'], {'grant_type': 'refresh_token', 'refresh_token': tokens['refresh_token'], 'client_id': config['client_id']})
        if result.get('error') in {'invalid_grant', 'invalid_client'}:
            del state[account]
            _vault(state)
            raise OAuthError('OAuth account revoked or expired. Login again')
        tokens = _tokens(result, tokens)
        record['tokens'] = tokens
        _vault(state)
    return tokens['access_token']


def accounts():
    return [{'account': name, 'endpoint': record['provider']['api_endpoint'], 'models': record['provider']['models'],
             'expires_at': record['tokens']['expires_at']} for name, record in _vault().items()]


def logout(account):
    state = _vault()
    record = state.pop(account, None)
    if record is None:
        raise OAuthError('Unknown OAuth account alias')
    _vault(state)
    config = provider_config(record['provider'])
    if config.get('revoke_endpoint'):
        result = _post(config['revoke_endpoint'], {'token': record['tokens'].get('refresh_token', record['tokens']['access_token']),
                       'client_id': config['client_id']}, empty_ok=True)
        if result.get('error'):
            raise OAuthError('Local account deleted. Provider revocation failed')


def main(argv=None):
    parser = argparse.ArgumentParser(description='Explicit provider OAuth device accounts')
    sub = parser.add_subparsers(dest='command', required=True)
    command = sub.add_parser('login')
    command.add_argument('account')
    command.add_argument('--provider', required=True, help='Trusted operator JSON provider configuration')
    sub.add_parser('list')
    sub.add_parser('logout').add_argument('account')
    args = parser.parse_args(argv)
    try:
        if args.command == 'login':
            with Path(args.provider).open('rb') as stream:
                raw = stream.read(32769)
            if len(raw) > 32768:
                raise OAuthError('Provider config is too large')
            login(args.account, json.loads(raw))
            print('Account connected')
        elif args.command == 'list':
            print(json.dumps(accounts(), indent=2))
        else:
            logout(args.account)
            print('Account disconnected')
        return 0
    except (OAuthError, OSError, ValueError) as exc:
        parser.exit(1, str(exc) + '\n')


if __name__ == '__main__':
    raise SystemExit(main())

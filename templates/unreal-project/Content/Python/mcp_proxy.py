"""Operator-configured Streamable HTTP MCP tools behind the backend contract."""
import json
import os
import uuid
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from action_contract import check


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError('MCP redirects are disabled')


class MCPProxy:
    def __init__(self, settings):
        self.url = settings['url']
        parsed = urlsplit(self.url)
        if parsed.username or parsed.password or parsed.fragment or not parsed.hostname:
            raise ValueError('Invalid MCP endpoint')
        if parsed.scheme != 'https' and not (parsed.scheme == 'http' and parsed.hostname in {'localhost', '127.0.0.1', '::1'}):
            raise ValueError('MCP requires HTTPS or loopback HTTP')
        self.allowed = settings['tools']
        if not isinstance(self.allowed, list) or not self.allowed or any(not isinstance(t, str) or not t for t in self.allowed):
            raise ValueError('MCP requires an explicit tool allowlist')
        self.session = None
        self.version = '2025-06-18'
        self.schemas = {}
        self.opener = build_opener(NoRedirect())

    def rpc(self, method, params, notify=False):
        ident = uuid.uuid4().hex
        body = {'jsonrpc': '2.0', 'method': method, 'params': params}
        if not notify:
            body['id'] = ident
        headers = {'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream',
                   'MCP-Protocol-Version': self.version}
        if self.session:
            headers['Mcp-Session-Id'] = self.session
        request = Request(self.url, data=json.dumps(body).encode(), headers=headers, method='POST')
        with self.opener.open(request, timeout=20) as response:
            session = response.headers.get('Mcp-Session-Id')
            if session:
                if len(session) > 1024 or not all(33 <= ord(c) <= 126 for c in session):
                    raise ValueError('Invalid MCP session')
                self.session = session
            if notify:
                return {}
            if 'text/event-stream' in response.headers.get('Content-Type', ''):
                size, lines, result = 0, [], None
                while size <= 1048576:
                    line = response.readline(1048577 - size)
                    if not line:
                        break
                    size += len(line)
                    if size > 1048576:
                        raise ValueError('MCP response exceeds one megabyte')
                    line = line.decode('utf8').rstrip('\r\n')
                    if line.startswith('data:'):
                        lines.append(line[5:].lstrip())
                    elif not line and lines:
                        message = json.loads('\n'.join(lines))
                        lines = []
                        if isinstance(message, dict) and message.get('id') == ident:
                            result = message
                            break
                if result is None:
                    raise ValueError('MCP stream has no correlated response')
            else:
                raw = response.read(1048577)
                if len(raw) > 1048576:
                    raise ValueError('MCP response exceeds one megabyte')
                result = json.loads(raw)
            if result.get('jsonrpc') != '2.0' or result.get('id') != ident or 'error' in result:
                raise ValueError('MCP response failed correlation or reported an error')
            return result['result']

    def connect(self):
        self.session = None
        result = self.rpc('initialize', {'protocolVersion': self.version, 'capabilities': {},
                          'clientInfo': {'name': 'unreal-harness', 'version': '1.0'}})
        if result.get('protocolVersion') != self.version:
            raise ValueError('Unsupported MCP protocol version')
        self.rpc('notifications/initialized', {}, notify=True)

    def discover(self, payload):
        if self.session is None:
            self.connect()
        tools, cursor = {}, None
        for _ in range(10):
            try:
                result = self.rpc('tools/list', {'cursor': cursor} if cursor else {})
            except HTTPError as exc:
                if exc.code != 404:
                    raise
                self.connect()
                result = self.rpc('tools/list', {'cursor': cursor} if cursor else {})
            for tool in result.get('tools', []):
                if tool.get('name') in self.allowed:
                    schema = tool.get('inputSchema')
                    if not isinstance(schema, dict) or schema.get('type') != 'object':
                        raise ValueError('MCP tool needs an object input schema')
                    tools[tool['name']] = {'name': tool['name'], 'inputSchema': schema}
            cursor = result.get('nextCursor')
            if not cursor:
                self.schemas = tools
                name = payload.get('tool') if isinstance(payload, dict) else None
                if name is not None:
                    if name not in self.allowed or name not in tools:
                        raise ValueError('MCP tool is unavailable or outside operator allowlist')
                    return {'tool': name, 'inputSchema': tools[name]['inputSchema']}
                return {'tools': list(tools.values()), 'complete': True}
        raise ValueError('MCP discovery pagination limit exceeded')

    def invoke(self, payload):
        name = payload.get('tool')
        if name not in self.allowed:
            raise ValueError('MCP tool is outside operator allowlist')
        self.discover({})
        if name not in self.schemas:
            raise ValueError('MCP tool is no longer available')
        args = payload.get('arguments', {})
        check(args, self.schemas[name]['inputSchema'], name, allow_refs=False)
        # Do not retry a call. A disconnected server may already have applied it.
        try:
            result = self.rpc('tools/call', {'name': name, 'arguments': args})
        except (OSError, URLError, ValueError) as exc:
            self.session = None
            self.schemas = {}
            raise ValueError('MCP call interrupted or rejected; outcome unknown, inspect before retrying') from exc
        if result.get('isError'):
            raise ValueError('MCP tool reported failure')
        return {'tool': name, 'result': result}


def register_mcp_backends(registry):
    path = os.environ.get('UNREAL_HARNESS_MCP_CONFIG')
    if not path:
        return
    with open(path, 'rb') as stream:
        raw = stream.read(32769)
    if len(raw) > 32768:
        raise ValueError('MCP config exceeds 32768 bytes')
    settings = json.loads(raw)
    if not isinstance(settings, list) or len(settings) > 8:
        raise ValueError('MCP config must list at most eight trusted endpoints')
    for entry in settings:
        proxy = MCPProxy(entry)
        registry.register({'backend_id': entry['backend_id'], 'version': '1.0', 'engine': 'MCP 2025-06-18',
                           'capabilities': ['discover', 'schema', 'call'],
                           'operations': {'inspect': proxy.discover, 'mutate': proxy.invoke}})

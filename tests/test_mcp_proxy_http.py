import json
import socket
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / 'templates/unreal-project/Content/Python'))
sys.path.insert(0, str(Path(__file__).parents[1] / 'unreal_harness/unreal/contracts'))
from mcp_proxy import MCPProxy


class MCPHTTPTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.tools = ['read', 'write']
        self.disconnect = False
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                method = request['method']
                owner.calls.append(request)
                if method == 'notifications/initialized':
                    self.send_response(202)
                    self.end_headers()
                    return
                if method == 'initialize':
                    result = {'protocolVersion': '2025-06-18', 'capabilities': {'tools': {}}}
                elif method == 'tools/list':
                    result = {'tools': [{'name': name, 'inputSchema': {'type': 'object',
                        'properties': {'value': {'type': 'integer'}}, 'required': ['value'],
                        'additionalProperties': False}} for name in owner.tools]}
                elif method == 'tools/call':
                    if owner.disconnect:
                        self.connection.shutdown(socket.SHUT_RDWR)
                        self.connection.close()
                        return
                    result = {'content': [{'type': 'text', 'text': 'done'}]}
                else:
                    raise AssertionError(method)
                data = json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result})
                self.send_response(200)
                self.send_header('Mcp-Session-Id', 'test-session')
                self.send_header('Content-Type', 'text/event-stream' if method == 'tools/list' else 'application/json')
                self.end_headers()
                if method == 'tools/list':
                    data = 'event: message\ndata: ' + data + '\n\n'
                self.wfile.write(data.encode())
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close)
        self.proxy = MCPProxy({'url': 'http://127.0.0.1:%d/mcp' % self.server.server_port,
                               'tools': ['read', 'write', 'new']})

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def test_discovery_schema_and_dynamic_tools(self):
        self.assertEqual({t['name'] for t in self.proxy.discover({})['tools']}, {'read', 'write'})
        self.tools.append('new')
        schema = self.proxy.discover({'tool': 'new'})
        self.assertEqual(schema['inputSchema']['required'], ['value'])
        self.assertEqual(self.proxy.invoke({'tool': 'new', 'arguments': {'value': 2}})['tool'], 'new')
        with self.assertRaises(ValueError):
            self.proxy.discover({'tool': 'hidden'})

    def test_disconnect_never_replays_mutation(self):
        self.disconnect = True
        with self.assertRaisesRegex(ValueError, 'outcome unknown'):
            self.proxy.invoke({'tool': 'write', 'arguments': {'value': 1}})
        calls = [r for r in self.calls if r['method'] == 'tools/call']
        self.assertEqual(len(calls), 1)
        self.assertIsNone(self.proxy.session)
        self.assertFalse(self.proxy.schemas)
        self.disconnect = False
        self.proxy.discover({})
        self.assertEqual(len([r for r in self.calls if r['method'] == 'tools/call']), 1)

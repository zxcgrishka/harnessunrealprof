import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from unreal_harness.mcp import load, MCPError


SERVER = '''import json,sys,os,time
for line in sys.stdin:
 r=json.loads(line)
 if 'id' not in r: continue
 method=r['method']
 if method=='initialize': value={'protocolVersion':'2025-11-25','capabilities':{'tools':{}}}
 elif method=='tools/list': value={'tools':[{'name':'echo','description':'Echo JSON','inputSchema':{'type':'object'}}]}
 elif method=='tools/call':
  a=r['params']['arguments']
  if a.get('sleep'): time.sleep(2)
  if a.get('oversize'): print('x'*1100000,flush=True);continue
  if a.get('mismatch'): r['id']+=1
  value={'content':[{'type':'text','text':json.dumps({'args':a,'secret':os.getenv('MCP_TEST_SECRET'),'explicit':os.getenv('EXPLICIT')})}]}
 else: value={}
 print(json.dumps({'jsonrpc':'2.0','id':r['id'],'result':value}),flush=True)
'''


class MCPTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        script = self.root / 'server.py'
        script.write_text(SERVER)
        self.path = self.root / 'mcp.json'
        self.config = dict(servers=dict(demo=dict(command=sys.executable,
            args=['-u', str(script)], env=dict(EXPLICIT='allowed'), timeout=1)))
        self.save()

    def save(self):
        self.path.write_text(json.dumps(self.config))

    def test_roundtrip_environment_and_shutdown(self):
        with patch.dict(os.environ, dict(MCP_TEST_SECRET='hidden')):
            with load(self.path) as pool:
                client = pool.clients['demo']
                self.assertIn('mcp.demo.echo', pool.catalog())
                data = json.loads(pool.call('mcp.demo.echo', dict(value=7))['content'][0]['text'])
                self.assertEqual(data, dict(args=dict(value=7), secret=None, explicit='allowed'))
            self.assertIsNotNone(client.process.poll())

    def test_timeout_and_bad_identity_kill_server(self):
        for args in (dict(sleep=True), dict(mismatch=True), dict(oversize=True)):
            with load(self.path) as pool:
                client = pool.clients['demo']
                with self.assertRaises(MCPError):
                    pool.call('mcp.demo.echo', args)
                self.assertIsNotNone(client.process.poll())

    def test_unknown_tool_never_reaches_server(self):
        with load(self.path) as pool:
            with self.assertRaises(MCPError):
                pool.call('mcp.demo.other', {})
            self.assertIn('content', pool.call('mcp.demo.echo', {}))

    def test_stateless_profile_has_metadata_and_no_initialize(self):
        script = self.root / 'server.py'
        script.write_text(SERVER.replace("method=r['method']", "method=r['method']\n if method=='initialize': sys.exit(7)\n assert r['params']['_meta']['io.modelcontextprotocol/protocolVersion']=='2026-07-28'"))
        self.config['servers']['demo']['protocol'] = '2026-07-28'
        self.save()
        with load(self.path) as pool:
            self.assertIn('content', pool.call('mcp.demo.echo', {}))

    def test_config_rejects_implicit_environment_and_shell_options(self):
        for setting in (dict(shell=True), dict(env=['SECRET']), dict(timeout=-1), dict(command=''), dict(args='--flag'), dict(command='server.cmd')):
            self.config['servers']['demo'].update(setting)
            self.save()
            with self.assertRaises(ValueError):
                load(self.path)
            self.setUp()


if __name__ == '__main__':
    unittest.main()

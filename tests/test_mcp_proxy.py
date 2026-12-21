import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / 'templates/unreal-project/Content/Python'))
sys.path.insert(0, str(Path(__file__).parents[1] / 'unreal_harness/unreal/contracts'))
from mcp_proxy import MCPProxy, register_mcp_backends


class MCPTests(unittest.TestCase):
    def proxy(self):
        return MCPProxy({'url': 'http://localhost:8000/mcp', 'tools': ['allowed']})

    def test_endpoint_and_tool_allowlist(self):
        with self.assertRaises(ValueError):
            MCPProxy({'url': 'http://remote.example/mcp', 'tools': ['a']})
        proxy = self.proxy()
        with patch.object(proxy, 'rpc') as rpc:
            with self.assertRaises(ValueError):
                proxy.invoke({'tool': 'forbidden'})
            rpc.assert_not_called()

    def test_discovery_exposes_only_allowed_schemas(self):
        proxy = self.proxy()
        proxy.session = 's'
        with patch.object(proxy, 'rpc', return_value={'tools': [
            {'name': 'allowed', 'inputSchema': {'type': 'object'}},
            {'name': 'hidden', 'inputSchema': {'type': 'object'}}]}):
            self.assertEqual([t['name'] for t in proxy.discover({})['tools']], ['allowed'])

    def test_invalid_args_fail_before_call(self):
        proxy = self.proxy()
        proxy.schemas = {'allowed': {'inputSchema': {'type': 'object', 'properties': {'x': {'type': 'integer'}}, 'required': ['x']}}}
        with patch.object(proxy, 'discover'), patch.object(proxy, 'rpc') as rpc:
            with self.assertRaises(ValueError):
                proxy.invoke({'tool': 'allowed', 'arguments': {'x': 'bad'}})
            rpc.assert_not_called()

    def test_interrupted_mutation_is_not_replayed(self):
        proxy = self.proxy()
        proxy.schemas = {'allowed': {'inputSchema': {'type': 'object'}}}
        with patch.object(proxy, 'discover'), patch.object(proxy, 'rpc', side_effect=TimeoutError) as rpc:
            with self.assertRaisesRegex(ValueError, "outcome unknown"):
                proxy.invoke({'tool': 'allowed'})
            self.assertEqual(rpc.call_count, 1)

    def test_disabled_registry_never_contacts_network(self):
        with patch.dict('os.environ', {}, clear=True), patch('mcp_proxy.MCPProxy') as proxy:
            register_mcp_backends(None)
            proxy.assert_not_called()

"""Operator configuration and lifetime for a finite set of MCP tools."""
import copy
import json
import math
from pathlib import Path
import re

from .stdio import MCPError, StdioClient, MAX_BYTES


def load(path):
    path = Path(path).resolve()
    if path.stat().st_size > 65536:
        raise ValueError('MCP configuration exceeds limit')
    config = json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(config, dict) or set(config) != {'servers'} or not isinstance(config['servers'], dict):
        raise ValueError('MCP config requires servers mapping')
    if len(config['servers']) > 8:
        raise ValueError('At most eight MCP servers are supported')
    servers = copy.deepcopy(config['servers'])
    for name, row in servers.items():
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,47}', name) or not isinstance(row, dict):
            raise ValueError('Invalid MCP server configuration')
        if set(row) - {'command', 'args', 'cwd', 'env', 'timeout', 'protocol'}:
            raise ValueError('Unknown MCP server setting')
        if row.get('protocol', '2025-11-25') not in {'2025-11-25', '2026-07-28'}:
            raise ValueError('Unsupported MCP protocol profile')
        if not isinstance(row.get('command'), str) or not row['command'].strip() or '\x00' in row['command']:
            raise ValueError('MCP command required')
        if Path(row['command']).suffix.lower() in {'.bat', '.cmd'}:
            raise ValueError('MCP requires an executable, not an implicit Windows shell script')
        args = row.get('args', [])
        if not isinstance(args, list) or len(args) > 128 or any(not isinstance(a, str) or '\x00' in a for a in args):
            raise ValueError('MCP args must be strings')
        env = row.get('env', {})
        if not isinstance(env, dict) or any(not isinstance(k, str) or not k or '=' in k or '\x00' in k
                or not isinstance(v, str) or '\x00' in v for k, v in env.items()):
            raise ValueError('MCP env must map names to explicit strings')
        timeout = row.get('timeout', 10)
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 120:
            raise ValueError('MCP timeout must be between zero and 120 seconds')
        if 'cwd' in row:
            if not isinstance(row['cwd'], str):
                raise ValueError('MCP cwd must be a path')
            directory = (path.parent / row['cwd']).resolve()
            if not directory.is_dir():
                raise ValueError('MCP cwd does not exist')
            row['cwd'] = str(directory)
        else:
            row['cwd'] = str(path.parent)
    return MCPPool(servers)


class MCPPool:
    def __init__(self, servers):
        self.servers = servers
        self.clients = {}
        self.tools = {}

    def __enter__(self):
        if self.clients:
            raise MCPError('MCP pool is already running')
        try:
            for name, config in self.servers.items():
                client = self.clients[name] = StdioClient(config)
                client.start()
                result = client.request('tools/list', {})
                if not isinstance(result, dict) or not isinstance(result.get('tools'), list) or result.get('nextCursor'):
                    raise MCPError('MCP requires a complete tool catalog')
                if len(result['tools']) > 128:
                    raise MCPError('MCP tool catalog exceeds limit')
                for tool in result['tools']:
                    if not isinstance(tool, dict) or not isinstance(tool.get('name'), str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', tool['name']):
                        raise MCPError('Invalid MCP tool name')
                    schema = tool.get('inputSchema')
                    if not isinstance(schema, dict) or schema.get('type') != 'object':
                        raise MCPError('MCP tool requires object input schema')
                    qualified = 'mcp.' + name + '.' + tool['name']
                    if qualified in self.tools:
                        raise MCPError('Duplicate MCP tool')
                    self.tools[qualified] = (name, copy.deepcopy(tool))
            return self
        except Exception:
            self.close()
            raise

    def catalog(self):
        return {name: dict(description=str(tool.get('description', ''))[:4000],
                           inputSchema=copy.deepcopy(tool['inputSchema']))
                for name, (_, tool) in self.tools.items()}

    def call(self, name, arguments):
        if name not in self.tools or not isinstance(arguments, dict):
            raise MCPError('Unknown MCP tool or invalid arguments')
        if len(json.dumps(arguments, allow_nan=False).encode('utf8')) > MAX_BYTES:
            raise MCPError('MCP arguments exceed limit')
        server, tool = self.tools[name]
        result = self.clients[server].request('tools/call', dict(name=tool['name'], arguments=arguments))
        if not isinstance(result, dict):
            raise MCPError('Invalid MCP tool result')
        return result

    def close(self):
        for client in self.clients.values():
            client.close()
        self.clients.clear()
        self.tools.clear()

    def __exit__(self, *_):
        self.close()

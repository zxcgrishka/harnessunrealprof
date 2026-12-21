"""Bounded JSON-line MCP transport with a private subprocess environment."""
import json
import os
import queue
import shutil
import subprocess
import threading
import time

MAX_BYTES = 1024 * 1024


class MCPError(RuntimeError):
    pass


class StdioClient:
    def __init__(self, config):
        self.config = config
        self.process = None
        self.sequence = 0
        self.lock = threading.Lock()
        self.messages = queue.Queue(maxsize=32)

    def start(self):
        env = {k: v for k, v in os.environ.items()
               if k.upper() in {'PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'PATHEXT'}}
        env.update(self.config.get('env', {}))
        command = shutil.which(self.config['command'], path=env.get('PATH'))
        if not command or command.lower().endswith(('.cmd', '.bat')):
            raise MCPError('MCP command must resolve to an executable without an implicit shell')
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        self.process = subprocess.Popen([command, *self.config.get('args', [])],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env, cwd=self.config.get('cwd'), shell=False, creationflags=flags)
        threading.Thread(target=self._read, daemon=True).start()
        try:
            if self.config.get('protocol') == '2026-07-28':
                result = self.request('server/discover', {})
                if not isinstance(result, dict):
                    raise MCPError('Invalid MCP discovery response')
                return
            result = self.request('initialize', dict(protocolVersion='2025-11-25',
                capabilities={}, clientInfo=dict(name='unreal-harness', version='0.1.0')))
            if not isinstance(result, dict) or result.get('protocolVersion') not in {'2025-11-25', '2025-06-18', '2024-11-05'}:
                raise MCPError('Unsupported MCP protocol version')
            self._send(dict(jsonrpc='2.0', method='notifications/initialized'))
        except Exception:
            self.close()
            raise

    def _read(self):
        try:
            while True:
                line = self.process.stdout.readline(MAX_BYTES + 1)
                if not line:
                    raise MCPError('MCP server closed stdout')
                if len(line) > MAX_BYTES or not line.endswith(b'\n'):
                    raise MCPError('MCP response exceeds line limit')
                value = json.loads(line)
                self.messages.put_nowait(value)
        except Exception as exc:
            try:
                self.messages.put_nowait(MCPError('MCP stream failed: ' + type(exc).__name__))
            except queue.Full:
                self.process.kill()

    def _send(self, payload):
        raw = json.dumps(payload, allow_nan=False, separators=(',', ':')).encode('utf8') + b'\n'
        if len(raw) > MAX_BYTES:
            raise MCPError('MCP request exceeds limit')
        completed = queue.Queue(maxsize=1)
        def write():
            try:
                self.process.stdin.write(raw)
                self.process.stdin.flush()
                completed.put(None)
            except Exception as exc:
                completed.put(exc)
        threading.Thread(target=write, daemon=True).start()
        error = completed.get(timeout=self.config.get('timeout', 10))
        if error is not None:
            raise MCPError('MCP write failed') from error

    def request(self, method, params):
        with self.lock:
            try:
                self.sequence += 1
                ident = self.sequence
                if self.config.get('protocol') == '2026-07-28':
                    params = dict(params, _meta={
                        'io.modelcontextprotocol/protocolVersion': '2026-07-28',
                        'io.modelcontextprotocol/clientInfo': dict(name='unreal-harness', version='0.1.0'),
                        'io.modelcontextprotocol/clientCapabilities': {}})
                self._send(dict(jsonrpc='2.0', id=ident, method=method, params=params))
                end = time.monotonic() + self.config.get('timeout', 10)
                for _ in range(64):
                    remaining = end - time.monotonic()
                    if remaining <= 0:
                        raise queue.Empty()
                    message = self.messages.get(timeout=remaining)
                    if isinstance(message, Exception):
                        raise message
                    if not isinstance(message, dict) or message.get('jsonrpc') != '2.0':
                        raise MCPError('Invalid MCP response')
                    if 'method' in message:
                        if 'id' in message:
                            self._send(dict(jsonrpc='2.0', id=message['id'], error=dict(code=-32601, message='Client method unavailable')))
                        continue
                    if type(message.get('id')) is not int or message['id'] != ident:
                        raise MCPError('MCP response identity mismatch')
                    if 'error' in message:
                        raise MCPError('MCP server returned a protocol error')
                    if 'result' not in message:
                        raise MCPError('MCP response missing result')
                    return message['result']
                raise MCPError('MCP notification limit exceeded')
            except (OSError, ValueError, queue.Empty, MCPError) as exc:
                self.close()
                raise MCPError('MCP request failed: ' + str(exc)) from exc

    def close(self):
        if self.process is None:
            return
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=2)
        for stream in (self.process.stdin, self.process.stdout):
            if stream:
                stream.close()

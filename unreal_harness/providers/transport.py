"""OpenAI-compatible HTTP and streaming shared by planner implementations."""
from __future__ import annotations

import json
import os
import time
from typing import Any, Dict
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .errors import PlanningFailure, ProviderError



class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def urlopen(request, timeout):
    # A redirect must never forward authorization or project context to another origin.
    return build_opener(_NoRedirect()).open(request, timeout=timeout)


def connection_settings(endpoint=None, api_key=None):
    endpoint = (endpoint or os.environ.get("UNREAL_HARNESS_LLM_ENDPOINT") or "http://127.0.0.1:11434/v1").rstrip("/")
    try:
        parsed = urlsplit(endpoint)
        parsed.port
    except ValueError as exc:
        raise ProviderError("Invalid endpoint: " + str(exc)) from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise ProviderError("Endpoint must be an HTTP(S) base URL without credentials, query or fragment")
    configured = (os.environ.get("UNREAL_HARNESS_LLM_ENDPOINT") or "http://127.0.0.1:11434/v1").rstrip("/")
    key = api_key
    if key is None and endpoint == configured:
        key = os.environ.get("UNREAL_HARNESS_LLM_API_KEY")
    if key and parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ProviderError("API credentials require HTTPS outside loopback")
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    return endpoint, headers


def list_models(*, endpoint=None, api_key=None, timeout=5.0):
    """Discover server model IDs without submitting a generation request."""
    endpoint, headers = connection_settings(endpoint, api_key)
    try:
        with urlopen(Request(endpoint + "/models", headers=headers), timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
        models = body.get("data") if isinstance(body, dict) else None
        if not isinstance(models, list) or any(not isinstance(model, dict) or not isinstance(model.get("id"), str) or not model["id"] for model in models):
            raise ValueError("expected a data array with model IDs")
        return sorted({model["id"] for model in models})
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        code = exc.code
        exc.close()
        raise ProviderError("Model discovery failed: HTTP {}: {}".format(code, detail)) from exc
    except (OSError, ValueError) as exc:
        raise ProviderError("Model discovery failed: {}".format(exc)) from exc


def model_info(*, endpoint=None, model=None, api_key=None, timeout=5.0):
    """LM Studio metadata GET only: never loads a model or starts a server."""
    endpoint, headers = connection_settings(endpoint, api_key)
    parsed = urlsplit(endpoint)
    origin = parsed.scheme + '://' + parsed.netloc
    try:
        with urlopen(Request(origin + '/api/v1/models', headers=headers), timeout=timeout) as response:
            body = json.loads(response.read().decode('utf-8'))
        models = body.get('models') if isinstance(body, dict) else None
        if not isinstance(models, list):
            raise ValueError('Expected models array in LM Studio API v1')
        matches = [m for m in models if isinstance(m, dict) and (m.get('key') == model or any(i.get('id') == model for i in m.get('loaded_instances', []) if isinstance(i, dict)))]
        if len(matches) != 1:
            raise ValueError('Model ID does not identify exactly one LM Studio model')
        native = matches[0]
        loaded = [i for i in native.get('loaded_instances', []) if isinstance(i, dict)]
        exact = [i for i in loaded if i.get('id') == model]
        contexts = [i.get('config', {}).get('context_length') for i in (exact or loaded)]
        contexts = [n for n in contexts if type(n) is int and n > 0]
        return {'model': model, 'advertised_context': native.get('max_context_length'),
                'server_context': min(contexts) if contexts else None, 'loaded_instances': loaded,
                'quantization': native.get('quantization'), 'capabilities': native.get('capabilities'),
                'source': 'GET /api/v1/models'}
    except (OSError, ValueError) as exc:
        raise ProviderError('Cannot read LM Studio model metadata: ' + str(exc)) from exc


class OpenAITransport:
    """Transport for Chat Completions and Responses.

    Implementations supply the endpoint, credentials, profile and task deadline.
    Responses continuation state belongs to the calling session and may be
    cleared by it after a task boundary or failed local execution.
    """


    def _request(self, payload: Dict[str, Any], headers: Dict[str, str]) -> Dict[str, Any]:
        from .responses import request_body, unpack
        responses = self.profile['api_style'] == 'responses'
        threshold = self.profile.get('compact_threshold') if responses and not getattr(self, '_probing', False) else None
        if responses:
            from ..diagnostics.observability import estimate_tokens
            wire = request_body(payload, self._previous_call if not getattr(self, '_probing', False) else None)
            window = min(self.profile['context_budget'], self.profile.get('server_context') or self.profile['context_budget'])
            reserve = max(self.profile['response_reserve'], self.profile['max_output_tokens'])
            if threshold and self._server_window and self._server_window[0] == (self.endpoint, self.model):
                wire['input'].insert(0, self._server_window[1])
            if estimate_tokens(wire) + reserve > window:
                wire = request_body(payload)
                if estimate_tokens(wire) + reserve > window:
                    raise PlanningFailure('Responses envelope exceeds configured context budget', 'context_limit')
            if threshold:
                wire['context_management'] = [{'type': 'compaction', 'compact_threshold': threshold}]
            payload = wire
        try:
            native = self._read_response(payload, headers, responses)
        except HTTPError as exc:
            if not threshold or exc.code not in (400, 422):
                raise
            # The local session summary is always available, even if the endpoint
            # cannot consume encrypted compaction items.
            exc.close()
            payload.pop('context_management')
            payload['input'] = [i for i in payload['input'] if i.get('type') != 'compaction']
            self._server_window = None
            native = self._read_response(payload, headers, responses)
        if not responses:
            return native
        body, call = unpack(native, tool='tools' in payload)
        if not getattr(self, '_probing', False):
            self._previous_call = (call, {'status': 'received', 'execution': 'unconfirmed'}) if call else None
            for item in native['output']:
                if threshold and item.get('type') == 'compaction' and isinstance(item.get('encrypted_content'), str):
                    compacted = {k: item[k] for k in ('id', 'type', 'encrypted_content') if k in item}
                    self._server_window = ((self.endpoint, self.model), compacted)
                    if getattr(self, 'trace_callback', None):
                        self.trace_callback({'kind': 'context_compaction', 'reason': 'server_threshold'})
        return body

    def _read_response(self, payload, headers, responses, *, retry=False):
        account = self.profile.get('oauth_account')
        if account:
            from .oauth import account_token
            self.api_key = account_token(account, self.endpoint, self.model, force_refresh=retry)
            _, headers = connection_settings(self.endpoint, self.api_key)
        path = '/responses' if responses else '/chat/completions'
        request = Request(self.endpoint + path, data=json.dumps(payload).encode('utf-8'), headers=headers, method='POST')
        timeout = self.timeout
        deadline = getattr(self, "task_deadline", None)
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Task time budget exhausted")
            timeout = min(timeout, remaining)
        request_deadline = min(time.monotonic() + timeout, deadline) if deadline is not None else time.monotonic() + timeout
        try:
            from .responses import interruptible_open
            opened = interruptible_open(urlopen, request, timeout, getattr(self, 'check_pause', None))
        except HTTPError as exc:
            if exc.code != 401 or not account or retry:
                raise
            exc.close()
            return self._read_response(payload, headers, responses, retry=True)
        with opened as response:
            from .responses import ResponseStream, interruptible_read
            from .response import ChatStream
            stream = (ResponseStream() if responses else ChatStream()) if payload.get("stream") else None
            chunks, size = [], 0
            while True:
                pause = getattr(self, "check_pause", None)
                if pause:
                    pause()
                remaining = request_deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError('Model request wall time budget exhausted')
                socket = getattr(getattr(getattr(response, 'fp', None), 'raw', None), '_sock', None)
                if socket is not None:
                    socket.settimeout(remaining)
                chunk = interruptible_read(response, pause, request_deadline)
                if not chunk:
                    break
                size += len(chunk)
                if size > 8 * 1024 * 1024:
                    raise ValueError('Model response exceeds 8 MiB limit')
                if stream is None:
                    chunks.append(chunk)
                elif stream.feed(chunk):
                    break
            if stream is not None:
                return stream.result()
            raw = b''.join(chunks).decode('utf-8')
            if self.profile['debug_raw'] and getattr(self, 'trace_callback', None):
                from ..diagnostics.observability import redact
                self.trace_callback({'kind': 'debug_raw_response', 'raw': redact(raw, (self.api_key,))})
            return json.loads(raw)

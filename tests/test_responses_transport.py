import io
import json
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from unreal_harness.execution.transport import FileExecutionTransport, UnrealExecutionError
from unreal_harness.providers.response import ResponseError, final_object
from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from unreal_harness.providers.responses import ResponseStream, interruptible_read, unpack


CALL = {'type': 'function_call', 'id': 'item', 'call_id': 'call42',
        'name': 'submit_decision', 'arguments': '{"commands":[]}'}
BODY = {'id': 'response', 'status': 'completed', 'output': [CALL]}
PAYLOAD = {'model': 'test', 'messages': [{'role': 'user', 'content': 'inspect'}],
           'response_format': {'type': 'json_schema', 'json_schema': {'schema': {'type': 'object'}}}}


class ResponsesTests(unittest.TestCase):
    def test_correlated_response_and_result_delivery(self):
        planner = OpenAICompatiblePlanner(model='test', profile={'api_style': 'responses'})
        with patch('unreal_harness.providers.transport.urlopen', side_effect=[io.BytesIO(json.dumps(BODY).encode()) for _ in range(2)]) as send:
            self.assertEqual(final_object(planner._request(PAYLOAD, {})), {'commands': []})
            planner._previous_call[1]['execution'] = 'failed'
            planner._request(PAYLOAD, {})
        request = send.call_args.args[0]
        self.assertTrue(request.full_url.endswith('/responses'))
        wire = json.loads(request.data)
        self.assertFalse(wire['store'])
        self.assertEqual(wire['input'][1]['call_id'], CALL['call_id'])
        self.assertEqual(json.loads(wire['input'][1]['output'])['execution'], 'failed')
        self.assertEqual(wire['tools'][0]['name'], CALL['name'])

    def test_stream_rejects_mixed_calls_and_missing_completion(self):
        def event(kind, **extras):
            return b'data: ' + json.dumps(dict(extras, type=kind)).encode() + b'\n\n'
        stream = ResponseStream()
        stream.feed(event('response.created', response={'id': 'response'}))
        stream.feed(event('response.output_item.added', item=CALL))
        with self.assertRaises(ResponseError):
            stream.result()
        with self.assertRaises(ResponseError):
            stream.feed(event('response.function_call_arguments.delta', item_id='other', delta='{}'))
        stream.feed(event('response.function_call_arguments.delta', item_id='item', delta=CALL['arguments']))
        self.assertTrue(stream.feed(event('response.completed', response=BODY)))
        self.assertEqual(stream.result(), BODY)
        for invalid in (dict(BODY, status='incomplete'), dict(BODY, output=[CALL, CALL]),
                        dict(BODY, output=[dict(CALL, name='level.delete_actor')])):
            with self.assertRaises(ResponseError):
                unpack(invalid, tool=True)

    def test_interrupt_during_blocking_read(self):
        release = threading.Event()

        class Blocked:
            def read1(self, size):
                release.wait(5)
                return b''

        def pause():
            raise InterruptedError('paused')
        try:
            with self.assertRaises(InterruptedError):
                interruptible_read(Blocked(), pause, time.monotonic() + 1)
        finally:
            release.set()

    def test_expired_account_refreshes_only_once(self):
        planner = OpenAICompatiblePlanner(model='test', endpoint='https://api.example/v1', profile={'oauth_account': 'work'})
        expired = HTTPError('https://api.example', 401, 'expired', {}, io.BytesIO())
        with patch('unreal_harness.providers.oauth.account_token', side_effect=['expired', 'new']) as token, \
                patch('unreal_harness.providers.transport.urlopen', side_effect=[expired, io.BytesIO(b'{}')]) as send:
            planner._request(PAYLOAD, {})
        self.assertTrue(expired.fp.closed)
        self.assertTrue(token.call_args.kwargs['force_refresh'])
        self.assertEqual(send.call_args.args[0].get_header('Authorization'), 'Bearer new')

    def test_stale_client_cannot_publish_after_another_writer(self):
        with tempfile.TemporaryDirectory() as directory:
            first = FileExecutionTransport(directory, timeout=0.1)
            second = FileExecutionTransport(directory, timeout=0.1)
            with self.assertRaisesRegex(UnrealExecutionError, 'Stale Editor'):
                with first.reasoning_session():
                    with second.session():
                        second._advance()
                    first.submit({'commands': []})
            self.assertFalse(first.input_path.exists())

    def test_server_compaction_falls_back_to_local_state(self):
        planner = OpenAICompatiblePlanner(model='test', profile={'api_style': 'responses', 'compact_threshold': 5000})
        compacted = dict(BODY, output=[{'type': 'compaction', 'encrypted_content': 'opaque'}, CALL])
        unsupported = HTTPError('url', 400, 'unsupported', {}, io.BytesIO())
        with patch.object(planner, '_read_response', side_effect=[compacted, unsupported, BODY]) as send:
            planner._request(PAYLOAD, {})
            self.assertEqual(planner._server_window[1]['encrypted_content'], 'opaque')
            planner._request(PAYLOAD, {})
            self.assertTrue(unsupported.fp.closed)
            self.assertNotIn('context_management', send.call_args.args[0])
            self.assertNotIn('opaque', json.dumps(send.call_args.args[0]))
            self.assertIsNone(planner._server_window)

    def test_pause_while_waiting_for_headers_closes_late_response(self):
        from unreal_harness.providers.responses import interruptible_open
        started, release, closed = threading.Event(), threading.Event(), threading.Event()
        class Late:
            def close(self):
                closed.set()
        def open_request(request, timeout):
            started.set()
            release.wait(4)
            return Late()
        def check():
            if started.is_set():
                raise InterruptedError('pause')
        try:
            with self.assertRaises(InterruptedError):
                interruptible_open(open_request, None, 2, check)
        finally:
            release.set()
        self.assertTrue(closed.wait(2))

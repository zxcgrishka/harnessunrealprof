"""Responses transport. A function submits one candidate for normal host validation."""
import json
import queue
import threading
import time

from .model_response import ResponseError


def request_body(chat, previous=None):
    messages = []
    for message in chat['messages']:
        content = message['content']
        if isinstance(content, list):
            converted = []
            for part in content:
                if part['type'] == 'text':
                    converted.append({'type': 'input_text', 'text': part['text']})
                elif part['type'] == 'image_url':
                    converted.append({'type': 'input_image', 'image_url': part['image_url']['url']})
                else:
                    raise ResponseError('Unsupported Responses input part')
            content = converted
        messages.append({'role': message['role'], 'content': content})
    body = {'input': messages, 'model': chat['model'], 'stream': chat.get('stream', False), 'store': False}
    for key in ('max_tokens', 'max_completion_tokens', 'max_output_tokens'):
        if key in chat:
            body['max_output_tokens'] = chat[key]
    if 'temperature' in chat:
        body['temperature'] = chat['temperature']
    if 'reasoning_effort' in chat:
        body['reasoning'] = {'effort': chat['reasoning_effort']}
    fmt = chat.get('response_format', {})
    if fmt.get('type') == 'json_schema':
        body.update(parallel_tool_calls=False, tool_choice={'type': 'function', 'name': 'submit_decision'},
                    tools=[{'type': 'function', 'name': 'submit_decision', 'strict': False,
                            'parameters': fmt['json_schema']['schema']}])
    elif fmt.get('type') == 'json_object':
        body['text'] = {'format': {'type': 'json_object'}}
    if previous:
        call, outcome = previous
        messages[0:0] = [call, {'type': 'function_call_output', 'call_id': call['call_id'],
                                 'output': json.dumps(outcome, ensure_ascii=False)}]
    return body


def unpack(response, *, tool):
    if not isinstance(response, dict) or response.get('error') or response.get('status') != 'completed':
        raise ResponseError('Incomplete or failed Responses request')
    items = [i for i in response.get('output', []) if i.get('type') not in ('reasoning', 'compaction')]
    if len(items) != 1 or items[0].get('status', 'completed') != 'completed':
        raise ResponseError('Expected one complete Responses decision')
    item = items[0]
    call = None
    if tool:
        if (item.get('type') != 'function_call' or item.get('name') != 'submit_decision'
                or not isinstance(item.get('call_id'), str) or not item['call_id']
                or not isinstance(item.get('arguments'), str)):
            raise ResponseError('Unexpected Responses function')
        call = {k: item[k] for k in ('type', 'name', 'call_id', 'arguments')}
        text = item['arguments']
    else:
        parts = item.get('content', [])
        if item.get('type') != 'message' or len(parts) != 1 or parts[0].get('type') != 'output_text':
            raise ResponseError('Expected one text response, no refusals or tools')
        text = parts[0]['text']
    return {'id': response.get('id'), 'usage': response.get('usage', {}),
            'choices': [{'finish_reason': 'stop', 'message': {'content': text}}]}, call


class ResponseStream:
    """Correlate SSE argument fragments with the authoritative completed item."""
    def __init__(self):
        self.buffer = bytearray()
        self.identity = self.final = self.item_id = self.call_id = None
        self.fragments = []
        self.sequence = -1

    def feed(self, chunk):
        self.buffer.extend(chunk)
        while b'\n' in self.buffer:
            line, _, self.buffer = self.buffer.partition(b'\n')
            if not line.startswith(b'data:'):
                continue
            event = json.loads(line[5:])
            kind = event['type']
            sequence = event.get('sequence_number', self.sequence + 1)
            if type(sequence) is not int or sequence <= self.sequence or self.final:
                raise ResponseError('Out-of-order Responses event')
            self.sequence = sequence
            response = event.get('response', {})
            if kind == 'response.created':
                if self.identity or not response.get('id'):
                    raise ResponseError('Ambiguous Responses identity')
                self.identity = response['id']
            if not self.identity or response.get('id', self.identity) != self.identity:
                raise ResponseError('Responses identity changed')
            if kind in {'error', 'response.failed', 'response.incomplete', 'response.refusal.delta'}:
                raise ResponseError('Responses generation failed or refused')
            if kind == 'response.output_item.added' and event['item']['type'] == 'function_call':
                if self.item_id or event['item']['name'] != 'submit_decision':
                    raise ResponseError('Unexpected or duplicate streamed tool')
                self.item_id, self.call_id = event['item']['id'], event['item']['call_id']
            if kind == 'response.function_call_arguments.delta':
                if not self.item_id or event['item_id'] != self.item_id:
                    raise ResponseError('Uncorrelated tool delta')
                self.fragments.append(event['delta'])
            if kind == 'response.completed':
                calls = [c for c in response['output'] if c['type'] == 'function_call']
                if calls or self.item_id:
                    if (len(calls) != 1 or not self.item_id or calls[0].get('id') != self.item_id
                            or calls[0].get('call_id') != self.call_id
                            or ''.join(self.fragments) != calls[0].get('arguments')):
                        raise ResponseError('Final tool call differs from its stream')
                if self.buffer.strip():
                    raise ResponseError('Data after terminal Responses event')
                self.final = response
                return True
        return False

    def result(self):
        if not self.final:
            raise ResponseError('Incomplete Responses stream')
        return self.final


def interruptible_read(response, pause, deadline):
    """Wake the owner even when the provider has stopped sending bytes."""
    if not pause:
        return response.read1(65536)
    done = queue.Queue(1)

    def read():
        try:
            done.put((response.read1(65536), None))
        except Exception as exc:
            done.put((None, exc))
    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    finished = False
    try:
        while True:
            try:
                chunk, error = done.get(timeout=0.15)
                finished = True
                if error:
                    raise error
                return chunk
            except queue.Empty:
                pause()
                if time.monotonic() >= deadline:
                    raise TimeoutError('Provider read deadline exceeded')
    finally:
        if not finished and reader.is_alive():
            sock = getattr(getattr(getattr(response, 'fp', None), 'raw', None), '_sock', None)
            if sock is not None:
                try:
                    sock.shutdown(2)
                except OSError:
                    pass

def interruptible_open(opener, request, timeout, pause):
    """Stop waiting for response headers on pause. Dispose of any late response."""
    if not pause:
        return opener(request, timeout=timeout)
    from concurrent.futures import Future, wait
    outcome = Future()
    deadline = time.monotonic() + timeout

    def send():
        try:
            response = opener(request, timeout=timeout)
        except Exception as error:
            outcome.set_exception(error)
        else:
            outcome.set_result(response)

    def discard(future):
        error = future.exception()
        stream = error if error is not None else future.result()
        if hasattr(stream, 'close'):
            stream.close()

    pause()
    threading.Thread(target=send, daemon=True).start()
    try:
        while not outcome.done():
            pause()
            if time.monotonic() >= deadline:
                raise TimeoutError('Timed out waiting for model response headers')
            wait([outcome], timeout=0.15)
    except BaseException:
        outcome.add_done_callback(discard)
        raise
    return outcome.result()

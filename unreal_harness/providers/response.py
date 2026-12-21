"""Fail-closed response envelope handling, independent of transport and planner."""
import copy
import json
import re


def parse_content(content):
    """Read only an explicit final JSON answer, never an example in reasoning."""
    if isinstance(content, list):
        content = "".join(part.get("text", "") if isinstance(part, dict) else str(part) for part in content)
    if isinstance(content, dict):
        return copy.deepcopy(content)
    if not isinstance(content, str):
        raise ValueError("Expected JSON content")
    text = content.strip()
    # Some Qwen-derived templates prefill the opening tag outside content.
    # Only an explicit unique closing boundary can establish the final channel.
    if "</think>" in text and not text.startswith(("<think>", "{", "[", '"', "```")):
        if text.count("</think>") != 1:
            raise ValueError("Ambiguous reasoning boundaries")
        text = text.split("</think>", 1)[1].strip()
    for opening, closing in (("<think>", "</think>"), ("<analysis>", "</analysis>"),
                             ("<|channel>thought", "<channel|>"), ("<|channel|>analysis", "<|channel|>final")):
        if text.startswith(opening):
            if closing not in text:
                raise ValueError("Unclosed reasoning channel; no final answer")
            text = text.split(closing, 1)[1].strip()
    for marker in ("<|channel>final", "<|channel|>final"):
        if text.startswith(marker):
            text = text[len(marker):].strip()
    fence = re.fullmatch(r"```(?:json)?\s*\n?(.*?)\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError("Final answer must be a JSON object")
    return value


class ResponseError(ValueError):
    def __init__(self, message, category='response_shape'):
        self.category = category
        super().__init__(message)


def final_object(body):
    if not isinstance(body, dict):
        raise ResponseError('Model response must be an object')
    if 'error' in body and body['error'] is not None:
        raise ResponseError('Model returned an API error', 'http_api')
    choices = body.get('choices')
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise ResponseError('Expected exactly one choices entry')
    choice = choices[0]
    reason = choice.get('finish_reason')
    if reason == 'length':
        raise ResponseError('Model output truncated; partial commands cannot execute', 'output_length')
    if reason in {'content_filter', 'refusal'}:
        raise ResponseError('Model refused the request', 'refusal')
    if reason not in (None, 'stop'):
        raise ResponseError('Unsupported finish_reason: ' + str(reason), 'finish_reason')
    message = choice.get('message')
    if not isinstance(message, dict):
        raise ResponseError('Expected choices[0].message object')
    if message.get('refusal'):
        raise ResponseError('Model refused the request', 'refusal')
    if message.get('tool_calls') or message.get('function_call'):
        raise ResponseError('Tool-call replies are unsupported by the JSON protocol', 'unsupported_action')
    content = message.get('content')
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and (part.get('type') == 'refusal' or part.get('refusal')):
                raise ResponseError('Model refused the request', 'refusal')
            if not isinstance(part, dict) or part.get('type') not in (None, 'text', 'output_text') or not isinstance(part.get('text'), str):
                raise ResponseError('Unsupported content part in JSON protocol')
    try:
        return parse_content(content)
    except (ValueError, TypeError) as exc:
        raise ResponseError('Invalid final JSON: ' + str(exc), 'json_parse') from exc


class ChatStream:
    """Assemble a single Chat Completions SSE response. Never dispatch deltas."""

    def __init__(self):
        self.buffer = bytearray()
        self.content = []
        self.finish = self.identity = self.usage = None
        self.done = False

    def feed(self, chunk):
        if self.done:
            raise ResponseError('Unexpected data after stream completion')
        self.buffer.extend(chunk)
        while b'\n' in self.buffer:
            line, _, rest = self.buffer.partition(b'\n')
            self.buffer = rest
            line = line.strip()
            if not line or line.startswith(b':'):
                continue
            if not line.startswith(b'data:'):
                raise ResponseError('Unsupported stream event')
            payload = line[5:].strip()
            if payload == b'[DONE]':
                if self.buffer.strip():
                    raise ResponseError('Unexpected data after stream completion')
                self.done = True
                return True
            event = json.loads(payload)
            if not isinstance(event, dict) or event.get('error'):
                raise ResponseError('Provider stream failed')
            if event.get('id'):
                if self.identity and self.identity != event['id']:
                    raise ResponseError('Stream identity changed')
                self.identity = event['id']
            choices = event.get('choices')
            if isinstance(event.get('usage'), dict):
                self.usage = event['usage']
                if choices == []:
                    continue
            if (not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict)
                    or choices[0].get('index', 0) != 0 or self.finish is not None):
                raise ResponseError('Ambiguous stream choice')
            choice = choices[0]
            delta = choice.get('delta')
            if not isinstance(delta, dict) or any(delta.get(k) for k in ('tool_calls', 'function_call', 'refusal')):
                raise ResponseError('Unsupported or refused stream delta')
            if delta.get('content') is not None:
                if not isinstance(delta['content'], str):
                    raise ResponseError('Expected streamed text')
                self.content.append(delta['content'])
            self.finish = choice.get('finish_reason')
        return False

    def result(self):
        if not self.done or self.finish not in ('stop', 'length', 'content_filter', 'refusal'):
            raise ResponseError('Incomplete or unsupported stream; no commands accepted')
        result = {'choices': [{'finish_reason': self.finish, 'message': {'content': ''.join(self.content)}}]}
        if self.usage is not None:
            result['usage'] = self.usage
        if self.identity:
            result['id'] = self.identity
        return result

"""Fail-closed response envelope handling, independent of transport and planner."""
from .protocol import parse_content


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

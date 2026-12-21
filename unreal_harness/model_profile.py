"""One validated, serializable local model profile shared by UI and CLI."""
import math

DEFAULTS = {
    'name': 'local', 'temperature': 0.0, 'max_output_tokens': 2048,
    'timeout': 300.0, 'context_budget': 16384, 'server_context': None,
    'advertised_context': None, 'response_reserve': 2048,
    'max_mutations': 12, 'max_reads': 6, 'catalog_size': 6, 'catalog_mode': 'auto',
    'max_corrections': 2, 'max_recoveries': 3, 'max_inspection_rounds': 6,
    'response_format': 'auto', 'allow_text': False, 'fast_path': True,
    'debug_raw': False, 'runtime_id': 'unspecified',
    'probe_schema': True, 'stream': False, 'api_style': 'chat', 'oauth_account': None, 'compact_threshold': None,
    'automatic_discovery': True,
    'progress_step_cap': 30,
    'visual_review': 'auto', 'image_input': None, 'image_sharing': None,
    'server_kind': 'openai_compatible',
    'send_temperature': True, 'token_limit_parameter': 'max_tokens',
    'max_steps': 16, 'max_commands': 80, 'max_commands_mode': 'auto',
    'task_timeout': 900.0, 'unreal_timeout': 120.0,
    'reasoning_parameter': None, 'reasoning_value': None,
    'worker_models': None, 'fallback_model': None, 'model_prices': None,
    'request_budget': None, 'token_budget': None,
    'continuous_vision': False,
}


def profile(values=None):
    values = values or {}
    if not isinstance(values, dict) or set(values) - set(DEFAULTS):
        raise ValueError('Unknown model profile settings')
    result = dict(DEFAULTS, **values)
    from .model_routing import validate
    validate(result)
    expanded = DEFAULTS.keys() - {
        'catalog_mode', 'max_commands_mode', 'worker_models', 'fallback_model',
        'model_prices', 'request_budget', 'token_budget', 'continuous_vision',
    } <= values.keys()
    if 'catalog_size' in values and 'catalog_mode' not in values:
        # Older CLI versions saved the entire expanded profile including the
        # old default. A sparse profile with an explicit size is a user cap.
        if not expanded or values['catalog_size'] != DEFAULTS['catalog_size']:
            result['catalog_mode'] = 'fixed'
    if result['catalog_mode'] not in ('auto', 'fixed'):
        raise ValueError('catalog_mode must be auto or fixed')
    if 'max_commands' in values and 'max_commands_mode' not in values:
        if not expanded or values['max_commands'] != DEFAULTS['max_commands']:
            result['max_commands_mode'] = 'fixed'
    if result['max_commands_mode'] not in ('auto', 'fixed'):
        raise ValueError('max_commands_mode must be auto or fixed')
    if result['max_commands_mode'] == 'auto' and result['max_commands'] != DEFAULTS['max_commands']:
        raise ValueError('max_commands_mode auto requires the default max_commands')
    if type(result['progress_step_cap']) is not int or not 0 <= result['progress_step_cap'] <= 30:
        raise ValueError('progress_step_cap must be between 0 and 30')
    if result['visual_review'] not in {'auto', 'off', 'required'}:
        raise ValueError('visual_review must be auto, off or required')
    for key in ('image_input', 'image_sharing'):
        if result[key] is not None and type(result[key]) is not bool:
            raise ValueError(key + ' must be boolean or null')
    if result['api_style'] not in ('chat', 'responses'):
        raise ValueError('api_style must be chat or responses')
    threshold = result['compact_threshold']
    if threshold is not None and (result['api_style'] != 'responses' or type(threshold) is not int
                                  or type(result['context_budget']) is not int or not 1 <= threshold < result['context_budget']):
        raise ValueError('compact_threshold requires Responses and a positive threshold below the context budget')
    account = result['oauth_account']
    if account is not None and (not isinstance(account, str) or not account.strip() or len(account) > 64):
        raise ValueError('Invalid OAuth account alias')
    for key in ('name', 'runtime_id'):
        if not isinstance(result[key], str) or not result[key] or len(result[key]) > 512:
            raise ValueError(key + ' must be a non-empty string up to 512 characters')
    for key in ('max_output_tokens', 'context_budget', 'response_reserve', 'max_mutations', 'max_reads', 'catalog_size'):
        if type(result[key]) is not int or result[key] < 1:
            raise ValueError(key + ' must be a positive integer')
    for key in ('max_corrections', 'max_recoveries'):
        if type(result[key]) is not int or not 0 <= result[key] <= 10:
            raise ValueError(key + ' must be between 0 and 10')
    for key in ('server_context', 'advertised_context'):
        if result[key] is not None and (type(result[key]) is not int or result[key] < 1):
            raise ValueError(key + ' must be a positive integer or null')
    if type(result['max_inspection_rounds']) is not int or not 1 <= result['max_inspection_rounds'] <= 12:
        raise ValueError('max_inspection_rounds must be between 1 and 12')
    for key in ('max_steps', 'max_commands'):
        lower, upper = (2, 30) if key == 'max_steps' else (1, 200)
        if type(result[key]) is not int or not lower <= result[key] <= upper:
            raise ValueError(key + ' outside supported range')
    for key in ('temperature', 'timeout', 'task_timeout', 'unreal_timeout'):
        if type(result[key]) not in (int, float) or not math.isfinite(result[key]) or result[key] < 0 or (key != 'temperature' and result[key] == 0):
            raise ValueError(key + ' must be finite and positive (temperature may be zero)')
    for key in ('allow_text', 'fast_path', 'debug_raw', 'probe_schema', 'automatic_discovery', 'send_temperature', 'stream', 'continuous_vision'):
        if type(result[key]) is not bool:
            raise ValueError(key + ' must be boolean')
    if result['response_format'] not in {'auto', 'json_schema', 'json_object', 'text'}:
        raise ValueError('Invalid response_format')
    if result['server_kind'] not in {'openai_compatible', 'lmstudio'}:
        raise ValueError('Invalid server_kind')
    if result['token_limit_parameter'] not in (None, 'max_tokens', 'max_completion_tokens'):
        raise ValueError('Invalid token_limit_parameter')
    if result['response_format'] == 'text' and not result['allow_text']:
        raise ValueError('Text output requires allow_text=true')
    if result['reasoning_parameter'] not in (None, 'reasoning_effort', 'enable_thinking'):
        raise ValueError('Unsupported reasoning parameter')
    if result['reasoning_parameter'] == 'reasoning_effort' and result['reasoning_value'] not in ('none', 'low', 'medium', 'high'):
        raise ValueError('Invalid reasoning_effort')
    if result['reasoning_parameter'] == 'enable_thinking' and type(result['reasoning_value']) is not bool:
        raise ValueError('enable_thinking must be boolean')
    window = min(result['context_budget'], result['server_context'] or result['context_budget'])
    if max(result['response_reserve'], result['max_output_tokens']) >= window:
        raise ValueError('Context must leave room for input and output')
    return result

"""Operator-selected workers and a shared per-invocation inference ledger."""
import copy
import math
import threading


def validate(settings):
    models = settings['worker_models'] if settings.get('worker_models') is not None else {}
    if not isinstance(models, dict) or set(models) - {'inspect', 'author', 'play'}:
        raise ValueError('worker_models requires inspect, author or play roles')
    prices = settings['model_prices'] if settings.get('model_prices') is not None else {}
    if not isinstance(prices, dict):
        raise ValueError('model_prices requires a model-to-rates mapping')
    for pair in prices.values():
        if (not isinstance(pair, list) or len(pair) != 2 or any(type(v) not in (int, float)
                or not math.isfinite(v) or v < 0 for v in pair)):
            raise ValueError('Provide nonnegative input and output prices per million tokens')
    fallback = settings.get('fallback_model')
    ids = list(models.values()) + list(prices) + ([] if fallback is None else [fallback])
    if any(not isinstance(m, str) or not m.strip() or len(m) > 256 or not m.isprintable() for m in ids):
        raise ValueError('Invalid model identifier')
    if (models or fallback) and (settings.get('oauth_account') or settings.get('api_style') == 'responses'):
        raise ValueError('Model switching requires stateless chat without account-bound credentials')
    for key in ('request_budget', 'token_budget'):
        value = settings.get(key)
        if value is not None and (type(value) is not int or value < 1):
            raise ValueError(key + ' must be a positive integer')


class InferenceBudget(RuntimeError):
    category = 'model_budget'


class Ledger:
    def __init__(self):
        self.lock = threading.Lock()
        self.rows = {}

    def reserve(self, model, profile, estimated):
        limit = estimated + profile['max_output_tokens']
        with self.lock:
            if sum(r['requests'] for r in self.rows.values()) >= (profile.get('request_budget') or math.inf):
                raise InferenceBudget('Model request budget exhausted')
            if sum(r['tokens'] for r in self.rows.values()) + limit > (profile.get('token_budget') or math.inf):
                raise InferenceBudget('Estimated token budget would be exceeded')
            row = self.rows.setdefault(model, dict(requests=0, tokens=0, input=0, output=0, unmetered=0))
            row['requests'] += 1
            row['unmetered'] += 1
            row['tokens'] += limit
        return limit

    def account(self, model, reserved, usage):
        if not isinstance(usage, dict):
            return
        inputs = usage.get('prompt_tokens', usage.get('input_tokens'))
        outputs = usage.get('completion_tokens', usage.get('output_tokens'))
        if any(type(n) is not int or n < 0 for n in (inputs, outputs)):
            return
        with self.lock:
            row = self.rows[model]
            row['input'] += inputs
            row['output'] += outputs
            row['tokens'] += inputs + outputs - reserved
            row['unmetered'] -= 1

    def report(self, prices):
        with self.lock:
            rows = copy.deepcopy(self.rows)
        for model, row in rows.items():
            rate = (prices or {}).get(model)
            row['cost'] = None if not rate or row['unmetered'] else (
                row['input'] * rate[0] + row['output'] * rate[1]) / 1_000_000
        return rows


def worker(parent, model):
    from .providers import OpenAICompatiblePlanner
    child = OpenAICompatiblePlanner(endpoint=parent.endpoint, model=model, api_key=parent.api_key,
                                   profile=dict(parent.profile), timeout=parent.timeout,
                                   max_corrections=parent.max_corrections)
    child.ledger = parent.ledger
    child.timeout, child.max_corrections = parent.timeout, parent.max_corrections
    child.context_extensions = copy.deepcopy(getattr(parent, 'context_extensions', {}))
    for name in ('disable_skills', 'disable_compaction', 'task_deadline', 'trace_callback', 'lifecycle', 'check_pause',
                 'project_instructions', 'prompt_context', 'observation_tools'):
        if hasattr(parent, name):
            setattr(child, name, getattr(parent, name))
    return child

"""Request budgets and content-free diagnostics."""
import copy
from dataclasses import dataclass
from ..diagnostics.observability import estimate_tokens

def context_limits(profile):
    window = min(profile['context_budget'], profile.get('server_context') or profile['context_budget'])
    return window, max(profile['response_reserve'], profile['max_output_tokens'])


class ContextBudgetExceeded(ValueError):
    def __init__(self, snapshot):
        self.snapshot = snapshot
        super().__init__('Input estimate {} + reserve {} exceeds context budget {}; no request submitted'.format(
            snapshot.estimated_tokens, snapshot.reserve, snapshot.window))


@dataclass
class ContextSnapshot:
    request: dict
    context: dict
    estimated_tokens: int
    before_tokens: int
    window: int
    reserve: int
    sections: list
    omitted: list

    def metrics(self):
        # Content and credentials never enter the context diagnostic event.
        return {'kind': 'context_snapshot', 'estimated_input_tokens': self.estimated_tokens,
                'before_estimated_tokens': self.before_tokens, 'window': self.window,
                'reserve': self.reserve, 'compacted': self.before_tokens != self.estimated_tokens,
                'sections': copy.deepcopy(self.sections), 'omitted_sections': list(self.omitted),
                'token_count_method': 'UTF-8 bytes / 2 estimate'}

    def parts(self):
        return {'system_instructions': estimate_tokens([m for m in self.request['messages'] if m['role'] == 'system']),
                'task_state': estimate_tokens({k: v for k, v in self.context.items()
                                              if k not in {'catalog', 'history', 'observations', 'tool_directory', 'tool_help', 'examples'}}),
                'tools_and_schema': estimate_tokens({'catalog': self.context.get('catalog'),
                    'wire_schema': self.request.get('response_format'), 'tool_help': self.context.get('tool_help')}),
                'observations': estimate_tokens({k: self.context.get(k) for k in ('history', 'observations')})}

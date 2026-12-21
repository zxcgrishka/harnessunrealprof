"""Dispatch atomic editor batches and explicitly configured external calls."""
import copy
import json
import uuid

from ..diagnostics.observability import redact
from ..security import signature


class ToolRegistry:
    def __init__(self, native, external=None, *, discover=None, authorize=None):
        self.discover_native = discover
        self.authorize = authorize
        self.allowed = None
        self.native = native
        self.external = external
        self.catalog = external.catalog() if external is not None else {}
        self.observations = []
        self.confirmed = set()
        if any(not name.startswith('mcp.') for name in self.catalog):
            raise ValueError('External tools must use a separate namespace')

    def restore(self, events):
        for event in events:
            if event.get('kind') == 'external_resolution':
                if event['outcome'] == 'applied':
                    self.confirmed.add(event['fingerprint'])
                self.observations.append(dict(tool=event['tool'], trusted=False, source='operator',
                                              outcome=event['outcome'], historical=True))
            elif event.get('kind') == 'external_response':
                self.observations.append(dict(event['result'], historical=True))

    def discover(self, agent, task, capabilities, actions, read_only):
        catalog, schemas = self.discover_native(agent, task, capabilities, actions, read_only)
        names = frozenset(row['name'] for row in catalog)
        if names.intersection(self.catalog) or len(names) != len(catalog):
            raise ValueError('Ambiguous tool registration')
        self.allowed = names
        return catalog, schemas

    def model_view(self):
        if not self.catalog:
            return {}
        return dict(external_tools=copy.deepcopy(self.catalog),
                    external_observations=copy.deepcopy(self.observations[-4:]))

    def submit(self, agent, document, phase):
        if any(str(c.get('action', '')).startswith('mcp.') for c in document.get('commands', [])
               if isinstance(c, dict)):
            raise ValueError('External tools cannot be used in Unreal batches or acceptance')
        return self.native(agent, document, phase)

    def external_call(self, agent, step, phase):
        name = step.get('tool_name')
        if (phase != 'action' or agent.read_only or agent.mode not in {'auto', 'review'}
                or agent.run_authority is not None or step.get('commands') != []
                or name not in self.catalog):
            raise ValueError('External tool outside current authority')
        raw = step['arguments_json']
        if not isinstance(raw, str) or len(raw) > 8192:
            raise ValueError('Invalid external arguments')
        args = json.loads(raw)
        if not isinstance(args, dict):
            raise ValueError('External arguments must be a JSON object')
        json.dumps(args, allow_nan=False)
        agent._check_pause()
        if agent.command_count >= agent.max_commands:
            raise RuntimeError('Task command budget exhausted')
        command = dict(id='external', action=name, arguments=args)
        if signature(command) in self.confirmed:
            raise ValueError('Operator already confirmed this external action')
        document = dict(run_id=uuid.uuid4().hex, commands=[command])
        if self.authorize is None:
            raise ValueError('External calls require an authorization policy')
        self.authorize(agent, document, phase)
        agent.command_count += 1
        agent._event(dict(kind='external_request', document=document))
        try:
            result = self.external.call(name, args)
        except (RuntimeError, ValueError, OSError) as exc:
            agent._event(dict(kind='external_error', request_id=document['run_id'], execution_status='unknown'))
            raise RuntimeError('Execution status is unknown for external tool ' + name) from exc
        safe = redact(result, (getattr(agent.planner, 'api_key', None),))
        observation = dict(tool=name, trusted=False, success=not result.get('isError'),
                           content=json.dumps(safe, ensure_ascii=False)[:4000])
        self.observations.append(observation)
        agent._event(dict(kind='external_response', request_id=document['run_id'], result=observation))
        agent._hooks('after_action', document=document, phase=phase, result=observation)

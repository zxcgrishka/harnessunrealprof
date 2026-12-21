"""Derive Play synchronization advice from recorded scenarios and observations."""
import copy

from ..contracts.action_contract import is_mutating


PLAY = 'gameplay.verify_startup'


def _scope(arguments):
    def path(value):
        if isinstance(value, str) and value.startswith('/') and ':' not in value:
            return value.split('.', 1)[0]
        return value
    return {key: path(arguments.get(key)) for key in ('world', 'game_mode', 'pawn')}


def _batches(history):
    for index, entry in enumerate(history):
        if entry.get('phase') in {'acceptance', 'deferred_verification'}:
            for command, result in zip(entry.get('probes', []), entry.get('results', [])):
                yield index, [command], result
        else:
            document = entry.get('document') or {}
            if document.get('dry_run') or 'preflight' in entry.get('phase', ''):
                continue
            yield index, document.get('commands', []), entry.get('result') or {}


def _trace(command, response):
    reply = next((item for item in response.get('commands', [])
                  if item.get('id') == command.get('id') and item.get('action') == PLAY
                  and not item.get('skipped')), {})
    data = reply.get('data') or {}
    return {step.get('index'): step for step in data.get('steps', []) if isinstance(step, dict)}


def play_guidance(history, criteria=()):
    """Produce evidence and advisory checks. Fixed acceptance remains caller-owned.

    Only actual, ordered successful waits qualify as examples. Matching uses the
    complete world/mode/pawn scope. Editor writes make older examples stale.
    A missing readiness observation leaves an input failure inconclusive.
    """
    waits, scenarios = [], []
    revision = 0
    for index, commands, response in _batches(history):
        if not isinstance(response, dict) or response.get('dry_run'):
            continue
        for command in commands:
            if command.get('action') != PLAY:
                if is_mutating(command):
                    revision += 1
                continue
            args = command.get('arguments') or {}
            scope = _scope(args)
            steps = args.get('steps') or []
            trace = _trace(command, response)
            contiguous = True
            for position, step in enumerate(steps):
                observed = trace.get(position, {})
                matches = observed.get('kind') == step.get('kind') and observed.get('passed') is True
                contiguous = contiguous and matches
                if contiguous and step.get('kind') == 'wait_state':
                    waits.append(dict(scope=scope, step=copy.deepcopy(step), history_index=index,
                                      step_index=position, revision=revision))
            if any(step.get('kind') == 'input_action' for step in steps):
                scenarios.append(dict(scope=scope, steps=steps, trace=trace, history_index=index,
                                      revision=revision, fixed=False))
    for criterion in criteria:
        command = criterion.get('command') or {}
        if command.get('action') == PLAY:
            args = command.get('arguments') or {}
            if any(step.get('kind') == 'input_action' for step in args.get('steps', [])):
                scenarios.append(dict(scope=_scope(args), steps=args['steps'], trace={},
                                      criterion_id=criterion.get('id'), revision=revision, fixed=True))

    inputs = []
    for scenario in scenarios[-8:]:
        steps, trace = scenario['steps'], scenario['trace']
        for position, step in enumerate(steps):
            if step.get('kind') != 'input_action':
                continue
            prior = [i for i in range(position) if steps[i].get('kind') == 'wait_state']
            confirmed = [i for i in prior if all(
                trace.get(j, {}).get('kind') == steps[j].get('kind') and trace.get(j, {}).get('passed') is True
                for j in range(i + 1))]
            failed_wait = next((i for i in prior if trace.get(i, {}).get('kind') == 'wait_state'
                                and trace[i].get('passed') is False), None)
            failed = next((item for j, item in sorted(trace.items())
                           if j >= position and item.get('passed') is False), None)
            examples = [wait for wait in waits if wait['scope'] == scenario['scope']
                        and all(scenario['scope'].values()) and wait['revision'] == revision]
            row = dict(scope=scenario['scope'], input_step=position,
                       readiness='observed_state' if confirmed else 'unconfirmed',
                       planned_wait=bool(prior), fixed=scenario['fixed'])
            if failed_wait is not None:
                row['readiness'] = 'failed_state_wait'
                row['readiness_failure'] = copy.deepcopy(trace[failed_wait])
            if 'criterion_id' in scenario:
                row['criterion_id'] = scenario['criterion_id']
            if 'history_index' in scenario:
                row['history_index'] = scenario['history_index']
                row['stale'] = scenario['revision'] != revision
            if failed:
                row['failure'] = copy.deepcopy(failed)
                row['interpretation'] = ('Behavior assertion failed after the recorded state wait.' if confirmed else
                                         'Input result failed without an observed readiness state. Cause remains unresolved.')
            if examples and not prior:
                row['suggested_wait_state'] = copy.deepcopy(examples[-1]['step'])
                row['suggestion_source'] = dict(history_index=examples[-1]['history_index'],
                                                step_index=examples[-1]['step_index'])
            inputs.append(row)

    return dict(version=1, observed_wait_states=[dict(scope=item['scope'], step=item['step'],
                history_index=item['history_index'], step_index=item['step_index'],
                stale=item['revision'] != revision) for item in waits[-6:]],
                input_scenarios=inputs[-12:],
                instruction='Before testing input, establish readiness from observed state conditions. '
                            'Use a matching successful wait_state as a candidate for new scenarios. '
                            'Every Play run must observe its own state. Preserve fixed acceptance criteria. '
                            'A delay alone does not establish readiness. Missing readiness evidence does not diagnose an input defect.')

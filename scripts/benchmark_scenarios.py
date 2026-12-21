"""Eight deterministic A/simulation scenarios; never connects to a model or Editor."""
import argparse
import copy
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from unreal_harness.unreal.contracts.action_contract import ACTION_METADATA, CONTRACT_FINGERPRINT
from unreal_harness.unreal.recipes import Recipe, command
from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from unreal_harness.session.agent import TaskAgent


def scenarios():
    return [
        ('folder', 'Create folder /Game/Target', {'operation': 'folder', 'arguments': {'path': '/Game/Target'}}),
        ('nested_folder', 'Create folder /Game/Environment/Rocks', {'operation': 'folder', 'arguments': {'path': '/Game/Environment/Rocks'}}),
        ('material', 'Create material M_Test in /Game/Materials with RGBA [0.1,0.2,0.8,1], metallic 1, roughness 0.3',
         {'operation': 'material', 'arguments': {'folder': '/Game/Materials', 'name': 'M_Test', 'base_color': [0.1, 0.2, 0.8, 1], 'metallic': 1, 'roughness': 0.3}}),
        ('material_instance', 'Set Roughness=0.4 in /Game/Materials/MI_Test',
         {'operation': 'material_instance', 'arguments': {'material_instance': '/Game/Materials/MI_Test', 'scalar': {'Roughness': 0.4}}}),
        ('object_read', 'Read Intensity on /Game/Maps/Test.Light',
         {'operation': 'object_read', 'arguments': {'object': '/Game/Maps/Test.Light', 'properties': ['Intensity']}}),
        ('two_objects', 'Create two actors of class /Script/Engine.Actor with labels Sphere_A and Sphere_B', {'operation': 'fallback'}),
        ('command_failure', 'Create folder /Game/Retry', {'operation': 'folder', 'arguments': {'path': '/Game/Retry'}}),
        ('large_read', 'Read Records on /Game/Data/DA_Test',
         {'operation': 'object_read', 'arguments': {'object': '/Game/Data/DA_Test', 'properties': ['Records']}}),
    ]


class Simulation:
    timeout = 1
    def __init__(self, case):
        self.case = case
        self.folders, self.assets, self.actors = {'/Game'}, {}, []
        self.documents = []
        self.fail_once = case == 'command_failure'
        self.failures = 0
        self.available_actions = set(ACTION_METADATA)
        self.assets['/Game/Materials/MI_Test'] = {'class': '/Script/Engine.MaterialInstanceConstant',
            'scalar_parameters': [{'name': 'Roughness', 'value': 0.8}], 'vector_parameters': [], 'static_switch_parameters': []}

    def submit(self, document, **kwargs):
        self.documents.append(copy.deepcopy(document))
        if document.get('dry_run'):
            return {'success': True, 'commands': []}
        results, changed = [], []
        for c in document['commands']:
            action, args = c['action'], c['arguments']
            data, success = {}, True
            if action == 'system.capabilities':
                data = {'actions': list(self.available_actions), 'graph_bridge_available': False,
                        'contract_fingerprint': CONTRACT_FINGERPRINT}
            elif action == 'content.list':
                assets = [p for p in self.assets if p.startswith(args.get('path', '/Game')) and args.get('query', '') in p]
                data = {'directory_exists': args.get('path') in self.folders, 'assets': assets, 'truncated': False, 'total': len(assets)}
            elif action == 'asset.search':
                records = [{'path': path, 'name': path.rsplit('/', 1)[-1], 'class': asset['class']}
                           for path, asset in self.assets.items() if path.startswith(args.get('path', '/Game') + '/')
                           and args.get('query', '').casefold() in path.casefold()
                           and (not args.get('class') or asset['class'].rsplit('.', 1)[-1] == args['class'].rsplit('.', 1)[-1])]
                offset, limit = args.get('offset', 0), args.get('limit', 200)
                data = {'assets': records[offset:offset + limit], 'total': len(records), 'offset': offset,
                        'has_more': offset + limit < len(records), 'truncated': offset + limit < len(records)}
            elif action == 'content.create_folder':
                if self.fail_once:
                    self.fail_once, success = False, False
                    self.failures += 1
                else:
                    self.folders.add(args['path'])
                    changed.append(args['path'])
                    data = {'path': args['path']}
            elif action == 'material.create':
                path = args['folder'] + '/' + args['name']
                self.assets[path] = {'class': '/Script/Engine.Material', 'path': path,
                    'scalar_parameters': [{'name': 'Metallic', 'value': args['metallic']}, {'name': 'Roughness', 'value': args['roughness']}],
                    'vector_parameters': [{'name': 'BaseColor', 'value': args['base_color']}]}
                changed.append(path)
                data = {'asset_path': path}
            elif action == 'material.inspect':
                data = copy.deepcopy(self.assets.get(args['material'], {}))
                success = bool(data)
            elif action == 'material_instance.set_parameters':
                path = args['material_instance']
                for kind in ('scalar', 'vector', 'static_switch'):
                    values = {p['name']: p['value'] for p in self.assets[path].get(kind + '_parameters', [])}
                    values.update(args.get(kind, {}))
                    self.assets[path][kind + '_parameters'] = [{'name': k, 'value': v} for k, v in values.items()]
                changed.append(path)
                data = {'material_instance': path}
            elif action == 'object.inspect':
                success = args['object'] in {'/Game/Maps/Test.Light', '/Game/Data/DA_Test'} and set(args['properties']) <= {'Intensity', 'Records'}
                data = {'path': args['object'], 'properties': {p: [{'id': 'Object_' + str(i), 'path': '/Game/Data/Entry_' + str(i), 'value': i} for i in range(2000)] if p == 'Records' else 1200 for p in args['properties']}} if success else {'simulation_error': 'Unknown object/property'}
            elif action == 'level.inspect':
                records = [actor for actor in self.actors if
                           (not args.get('class') or actor['class'] == args['class']) and
                           args.get('query', '').casefold() in (actor['name'] + ' ' + actor['label']).casefold()]
                data = {'actors': copy.deepcopy(records[:args.get('limit', 200)]), 'total': len(records),
                        'truncated': len(records) > args.get('limit', 200)}
            elif action == 'level.spawn_actor':
                data = {'name': args['actor_label'], 'label': args['actor_label'], 'class': args['class']}
                self.actors.append(data)
                changed.append(args['actor_label'])
            else:
                success = False
                data = {'simulation_error': 'Action is outside the simulated backend coverage'}
            results.append({'id': c['id'], 'action': action, 'success': success, 'data': data,
                            **({'error': 'Injected known native failure'} if not success else {})})
        return {'success': all(c['success'] for c in results), 'commands': results, 'changed_objects': changed}


def golden_state(world, case, intent):
    """Independent expected state/read scope, not the planner's success assertion."""
    if case == 'two_objects':
        return len(world.actors) == 2 and {'Sphere_A', 'Sphere_B'} == {a['label'] for a in world.actors} and all(a['class'] == '/Script/Engine.Actor' for a in world.actors)
    args = intent['arguments']
    if intent['operation'] == 'folder':
        return args['path'] in world.folders and (case != 'command_failure' or world.failures == 1)
    if intent['operation'] == 'material':
        data = world.assets.get(args['folder'] + '/' + args['name'], {})
        scalar = {p['name']: p['value'] for p in data.get('scalar_parameters', [])}
        vector = {p['name']: p['value'] for p in data.get('vector_parameters', [])}
        return scalar.get('Metallic') == args['metallic'] and scalar.get('Roughness') == args['roughness'] and vector.get('BaseColor') == args['base_color']
    if intent['operation'] == 'material_instance':
        data = world.assets.get(args['material_instance'], {})
        return all(all({p['name']: p['value'] for p in data.get(kind + '_parameters', [])}.get(name) == value for name, value in args.get(kind, {}).items()) for kind in ('scalar', 'vector', 'static_switch'))
    return any(c['action'] == 'object.inspect' and c['arguments'].get('object') == args['object'] and set(args['properties']) <= set(c['arguments'].get('properties', []))
               for d in world.documents if not d.get('dry_run') for c in d['commands'])


def measure(case, task, intent, fast):
    world = Simulation(case)
    planner = OpenAICompatiblePlanner(model='deterministic-oracle', max_corrections=0,
                                      profile={'fast_path': fast, 'probe_schema': False})
    if case == 'two_objects':
        reads = [command('level.inspect', {})]
        mutations = [command('level.spawn_actor', {'class': '/Script/Engine.Actor', 'actor_label': name}, name) for name in ('Sphere_A', 'Sphere_B')]
        criteria = [{'id': 'check_' + name, 'description': 'Verify ' + name, 'command': reads[0], 'path': 'actors',
                     'operator': 'contains', 'value': {'label': name}} for name in ('Sphere_A', 'Sphere_B')]
    else:
        recipe = Recipe(intent, task, set(ACTION_METADATA))
        reads, criteria = recipe.reads, recipe.criteria
        mutations = [] if intent['operation'] == 'object_read' else [command(recipe.action, recipe.args)]
    request_log, output_log = [], []
    def request(payload, headers):
        request_log.append(copy.deepcopy(payload))
        instruction = payload['messages'][0]['content']
        if 'Select relevant Unreal' in instruction:
            listed = {m['name'] for m in json.loads(payload['messages'][1]['content'])['catalog']}
            answer = {'outcome': 'editor_result', 'actions': sorted({c['action'] for c in reads + mutations} & listed)}
        elif 'Classify the COMPLETE' in instruction:
            answer = intent
        elif json.loads(payload['messages'][1]['content']).get('stage') == 'criteria':
            answer = {'status': 'ready', 'goal': task, 'criteria': criteria}
        elif 'Recover a failed Unreal' in instruction:
            answer = {'strategy': 'inspect', 'reason': 'Inspect state after known failure', 'commands': reads}
        else:
            context = json.loads(payload['messages'][1]['content'])
            phase = context['phase']
            mutated = bool(world.actors) if case == 'two_objects' else bool(world.assets.get('/Game/Materials/M_Test')) if case == 'material' else world.assets['/Game/Materials/MI_Test']['scalar_parameters'][0]['value'] == 0.4 if case == 'material_instance' else intent.get('arguments', {}).get('path') in world.folders
            if phase in {'research', 'reconcile'}:
                answer = {'status': 'act', 'reason': 'Inspect native state', 'commands': reads}
            elif mutated or not mutations:
                answer = {'status': 'finish', 'reason': 'Host must check all requirements', 'commands': []}
            else:
                commands = copy.deepcopy(mutations)
                if world.failures:
                    commands[0]['arguments']['conflict_mode'] = 'reuse'
                answer = {'status': 'act', 'reason': 'Apply requested change', 'commands': commands}
        output_log.append(json.dumps(answer, ensure_ascii=False))
        return {'choices': [{'message': {'content': output_log[-1]}, 'finish_reason': 'stop'}]}
    planner._request = request
    report = TaskAgent(world, planner).run(task, read_only=case in {'object_read', 'large_read'})
    return {'scenario': case, 'mode': 'fast' if fast else 'ordinary_agent', 'verification_mode': 'A: simulation',
            'llm_requests': len(request_log), 'input_characters': planner.metrics['input_characters'],
            'estimated_input_tokens': planner.metrics['estimated_input_tokens'], 'token_method': 'UTF-8 bytes / 2 estimate',
            'output_characters': sum(map(len, output_log)), 'steps': report['steps'],
            'native_commands': sum(len(d['commands']) for d in world.documents if not d.get('dry_run')),
            'recoveries': report['recovery_attempts'], 'elapsed_seconds': report['elapsed_seconds'], 'complete': report['success'] and golden_state(world, case, intent),
            'independent_state_check': golden_state(world, case, intent), 'error': report.get('error'),
            'changed_objects': report['changed_objects']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / 'Saved/HarnessReadiness/scenarios.json')
    args = parser.parse_args()
    results = [measure(*case, fast) for case in scenarios() for fast in (False, True)]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps({'mode': 'A only; no real inference or native execution',
        'comparison': 'same revision, ordinary agent vs enabled recipes; capability probe excluded (warm-cache configuration)',
        'cases': results}, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    for item in results:
        print('{} {} requests={} complete={} {}'.format(item['scenario'], item['mode'], item['llm_requests'], item['complete'], item['error'] or ''))
    print('Report: ' + str(args.output))
    return 0 if all(r['complete'] for r in results) else 1


if __name__ == '__main__':
    raise SystemExit(main())

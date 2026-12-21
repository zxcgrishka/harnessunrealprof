"""Deterministic protocol benchmark. Simulation only: no model or Unreal access."""
import argparse
import copy
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))
from test_task_agent import World, CRITERIA, CREATE, FINISH, RESEARCH
from unreal_harness.unreal.contracts.action_contract import ACTION_METADATA, CONTRACT_FINGERPRINT
from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from unreal_harness.session.agent import TaskAgent


def measure():
    world = World()
    original = world.submit
    def submit(document, **kwargs):
        result = original(document, **kwargs)
        if document['commands'][0]['action'] == 'system.capabilities':
            result['commands'][0]['data'].update(actions=list(ACTION_METADATA), contract_fingerprint=CONTRACT_FINGERPRINT)
        return result
    world.submit = submit
    planner = OpenAICompatiblePlanner(model='simulation-oracle', max_corrections=0, profile={'probe_schema': False})
    requests, outputs = [], []
    def request(payload, headers):
        requests.append(copy.deepcopy(payload))
        system = payload['messages'][0]['content']
        if 'Select relevant Unreal' in system:
            answer = {'outcome': 'editor_result', 'actions': ['content.list', 'content.create_folder']}
        elif 'intent' in system.lower() and 'fast' in system.lower():
            answer = {'operation': 'folder', 'arguments': {'path': '/Game/Target'}}
        elif 'Define executable acceptance' in system:
            answer = {'status': 'ready', 'goal': 'Create folder', 'criteria': CRITERIA}
        else:
            context = json.loads(payload['messages'][1]['content'])
            answer = RESEARCH if context['phase'] in {'research', 'reconcile'} else FINISH if '/Game/Target' in world.folders else CREATE
        outputs.append(json.dumps(answer, ensure_ascii=False))
        return {'choices': [{'message': {'content': outputs[-1]}, 'finish_reason': 'stop'}]}
    planner._request = request
    report = TaskAgent(world, planner).run('Create folder /Game/Target')
    return {'mode': 'A: simulation', 'scenario': 'folder', 'llm_requests': len(requests),
            'input_characters': sum(sum(len(m['content']) for m in p['messages']) + len(json.dumps(p.get('response_format', {}))) for p in requests),
            'output_characters': sum(map(len, outputs)), 'steps': report.get('steps'),
            'unreal_commands': sum(len(d['commands']) for d in world.documents if not d.get('dry_run')),
            'retries': report.get('recovery_attempts', 0), 'complete': report['success'],
            'error': report.get('error'), 'confirmed_target': '/Game/Target' in world.folders}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args()
    result = measure()
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + '\n', encoding='utf-8')
    print(text)

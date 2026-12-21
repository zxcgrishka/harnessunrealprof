"""Architectural boundaries for the installed Python package."""
import ast
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import unittest


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / 'unreal_harness'
ROOT_MODULES = {
    '__init__', '__main__', 'cli', 'config', 'instructions', 'loop',
    'model_loop', 'model', 'policy', 'trace',
}
REQUIRED_PACKAGES = {
    'context', 'prompts', 'hooks', 'mcp', 'phases', 'skills', 'subagents', 'tools',
    'planning', 'memory', 'recovery', 'verification', 'execution',
    'providers', 'session', 'security', 'diagnostics', 'unreal',
}


def module_name(path):
    relative = path.relative_to(PACKAGE).with_suffix('')
    parts = relative.parts
    return '.'.join(parts[:-1] if parts[-1] == '__init__' else parts)


def import_graph():
    paths = sorted(PACKAGE.rglob('*.py'))
    modules = {module_name(path): path for path in paths}
    graph = {name: set() for name in modules}

    def add_if_local(source, target):
        if target in modules and target != source:
            graph[source].add(target)

    for source, path in modules.items():
        tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
        package = source if path.name == '__init__.py' else source.rpartition('.')[0]
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.startswith('unreal_harness.'):
                        add_if_local(source, alias.name.partition('.')[2])
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    parts = package.split('.') if package else []
                    base = '.'.join(parts[:len(parts) - node.level + 1])
                    target = '.'.join(filter(None, (base, node.module)))
                elif node.module == 'unreal_harness' or (node.module or '').startswith('unreal_harness.'):
                    target = node.module.partition('.')[2]
                else:
                    continue
                for alias in node.names:
                    child = '.'.join(filter(None, (target, alias.name)))
                    add_if_local(source, child if child in modules else target)
    return graph


def dependencies(graph, start):
    visited = set()
    pending = list(graph[start])
    while pending:
        name = pending.pop()
        if name not in visited:
            visited.add(name)
            pending.extend(graph[name])
    return visited


def strongly_connected_components(graph):
    index = 0
    indices, lowlinks = {}, {}
    stack, on_stack, components = [], set(), []

    def visit(node):
        nonlocal index
        indices[node] = lowlinks[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)
        for child in graph[node]:
            if child not in indices:
                visit(child)
                lowlinks[node] = min(lowlinks[node], lowlinks[child])
            elif child in on_stack:
                lowlinks[node] = min(lowlinks[node], indices[child])
        if lowlinks[node] == indices[node]:
            component = []
            while True:
                child = stack.pop()
                on_stack.remove(child)
                component.append(child)
                if child == node:
                    break
            if len(component) > 1 or node in graph[node]:
                components.append(sorted(component))

    for node in graph:
        if node not in indices:
            visit(node)
    return components


class ArchitectureTests(unittest.TestCase):
    def test_only_composition_root_modules_remain_at_package_root(self):
        actual = {path.stem for path in PACKAGE.glob('*.py')}
        self.assertEqual(actual, ROOT_MODULES,
                         'Package-root modules should be facades or composition roots')

    def test_all_modules_have_acyclic_import_dependencies(self):
        graph = import_graph()
        cycles = strongly_connected_components(graph)
        self.assertEqual(cycles, [], 'Import cycles: ' + repr(cycles))

    def test_dependency_boundaries(self):
        graph = import_graph()
        forbidden = {'loop', 'phases', 'cli', 'session.agent'}
        for name in ('model_loop', 'model', 'providers.transport', 'context.manager',
                     'tools.registry', 'skills', 'mcp', 'subagents', 'providers.profile'):
            with self.subTest(module=name):
                paths = dependencies(graph, name)
                self.assertFalse({dep for dep in paths if dep.split('.')[0] in forbidden | {'unreal'}
                                  or dep in forbidden})
        for name, imports in graph.items():
            if name.startswith('unreal.'):
                self.assertFalse({dep for dep in imports if dep.split('.')[0] in forbidden
                                  or dep in forbidden}, name)
            if name != '__main__':
                self.assertNotIn('cli', imports, name)

    def test_engine_subpackages(self):
        for name in ('blueprint', 'materials', 'gameplay', 'scene', 'spatial', 'visual', 'contracts'):
            self.assertTrue((PACKAGE / 'unreal' / name / '__init__.py').is_file(), name)

    def test_layer_packages_exist(self):
        missing = sorted(name for name in REQUIRED_PACKAGES if not (PACKAGE / name).is_dir())
        self.assertEqual(missing, [], 'Missing architecture packages: ' + ', '.join(missing))


    def test_isolated_imports(self):
        for module in ('model_loop', 'providers.transport', 'context.manager', 'tools.registry'):
            with self.subTest(module=module):
                subprocess.run([sys.executable, '-c',
                                f'import sys, unreal_harness.{module}\n'
                                'assert not any(n.startswith("unreal_harness.unreal") for n in sys.modules)'],
                               check=True, cwd=ROOT)


class SchedulerTests(unittest.TestCase):
    def test_custom_workflow_can_finish_verification_at_budget_and_resets_state(self):
        from unreal_harness.model_loop import Next, Workflow, run_model_loop
        calls = []

        def prepare(agent, task, read_only, state):
            self.assertIs(state, agent.loop_state)
            calls.append((task, read_only, state.verify))

        def decide(agent, task, read_only, state):
            agent.step_count += 1
            return Next.EXECUTE

        def execute(agent, task, read_only, state):
            calls.append(state.handler)
            return Next.VERIFY

        def verify(agent, task, read_only, state):
            calls.append(state.handler)
            return {'success': True}

        workflow = Workflow((prepare,), decide, verify, execute, SimpleNamespace, lambda state: False)
        agent = SimpleNamespace(step_count=0, max_steps=1)
        result = run_model_loop(agent, 'first', read_only=False, verify=True, workflow=workflow)
        self.assertEqual(result, {'success': True})
        previous = agent.loop_state
        result = run_model_loop(agent, 'second', read_only=True, verify=False, workflow=workflow)
        self.assertEqual(result['phase'], 'budget')
        self.assertIsNot(previous, agent.loop_state)
        self.assertEqual(calls, [('first', False, True), 'execute', 'verify', ('second', True, False)])

    def test_unknown_transition_cannot_trigger_execution(self):
        from unreal_harness.model_loop import Workflow, run_model_loop
        agent = SimpleNamespace(step_count=0, max_steps=1)
        workflow = Workflow((), lambda *args: 'execute', self.fail, self.fail, SimpleNamespace, lambda state: False)
        with self.assertRaisesRegex(TypeError, 'Invalid phase result'):
            run_model_loop(agent, 'invalid', read_only=True, verify=True, workflow=workflow)


if __name__ == '__main__':
    unittest.main()

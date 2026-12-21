"""Host checks for an ordered plan that builds one new Blueprint."""
import json
import re

from ..contracts.action_contract import references, validate_document
from ..recipes import coverage_errors, explicit_requirements, literal_paths

BLUEPRINT_WRITES = {'blueprint.create', 'blueprint.edit', 'blueprint.compile'}
COMPONENT_OPS = {'add_component', 'set_component_transform'}


def named_components(task):
    return re.findall(r'\b(?:компонент\s+|component\s+)?(\w+Component)\s+(?:component\s+)?'
                      r'(?:named|called|с\s+именем)\s+["«]?(\w+)', task, re.I)


def blueprint_criteria(task, commands):
    validate_document({'commands': commands})
    if not commands or commands[0]['action'] != 'blueprint.create':
        raise ValueError('Blueprint plan must begin by creating one new asset')
    for command in commands:
        args = command['arguments']
        if (set(command) != {'id', 'action', 'arguments'} or any(references(args))
                or args.get('conflict_mode', 'fail') != 'fail' or args.get('replace_existing')):
            raise ValueError('Blueprint plan requires unconditional commands without replacement')
    create = commands[0]['arguments']
    folder, name = create['folder'], create['name']
    package = folder + '/' + name
    target = package + '.' + name
    requested_folders = {p for p in literal_paths(task) if p.startswith('/Game/')}
    without_paths = re.sub(r'/(?:Game|Engine|Script)/[A-Za-z0-9_./-]+', ' ', task)
    requested_names = explicit_requirements(without_paths)
    if ((requested_folders and folder not in requested_folders)
            or (requested_names and not re.search(r'(?<!\w)' + re.escape(name) + r'(?!\w)', task))):
        raise ValueError('Blueprint destination is not explicitly requested')
    components = {}
    compiled = saved = True  # blueprint.create compiles and saves the new package.
    for command in commands[1:]:
        action, args = command['action'], command['arguments']
        if action not in {'blueprint.edit', 'blueprint.compile'} or args['blueprint'] not in {package, target}:
            raise ValueError('All edits must target the newly created Blueprint')
        if action == 'blueprint.compile':
            compiled = True
            saved = saved or args.get('save', False)
            continue
        compiled, saved = args.get('compile', True), args.get('save', True)
        for operation in args['operations']:
            kind, component = operation['operation'], operation.get('component_name')
            if kind not in COMPONENT_OPS or operation.get('conflict_mode', 'fail') != 'fail':
                raise ValueError('Only new components and their transforms are supported by this plan')
            if kind == 'add_component':
                if component.casefold() in {'defaultsceneroot', *(key.casefold() for key in components)}:
                    raise ValueError('Component names must be unique')
                parent = operation.get('attach_to')
                if parent and parent != 'DefaultSceneRoot' and parent not in components:
                    raise ValueError('Create the parent before attaching a child: ' + parent)
                components[component] = {'name': component + '_GEN_VARIABLE', 'class': operation['component_type']}
                if parent:
                    components[component].update(parent=parent, hierarchy_known=True)
            else:
                if component not in components:
                    raise ValueError('Transform target must have been added in this plan')
                for field in ('location', 'rotation', 'scale'):
                    if field in operation:
                        components[component]['relative_' + field] = operation[field]
    if not compiled or not saved:
        raise ValueError('The final Blueprint must be compiled and saved')
    requested = named_components(task)
    for kind, component in requested:
        actual = components.get(component, {}).get('class', '').rsplit('.', 1)[-1]
        if actual.casefold() != kind.casefold():
            raise ValueError(f'Plan omitted requested component {kind} named {component}')
    # A later edit can supersede an earlier transform before verification.
    vectors = [v for record in components.values() for k, v in record.items() if k.startswith('relative_')]
    expected_classes = {create['parent_class'], *(value['class'] for value in components.values())}
    if {path for path in literal_paths(task) if path.startswith('/Script/')} - expected_classes:
        raise ValueError('Plan omitted an explicitly requested native class')
    for raw in re.findall(r'\[[^\[\]\n]+\]', task):
        try:
            value = json.loads(raw)
        except ValueError:
            continue
        if len(value) == 3 and all(type(v) in (int, float) for v in value) and value not in vectors:
            raise ValueError('Plan omitted an explicit component transform: ' + raw)
    probe = {'id': 'bp_check', 'action': 'blueprint.inspect', 'arguments': {'blueprint': target}}
    checks = [
        {'id': 'bp_parent', 'description': 'Blueprint parent', 'command': probe,
         'path': 'parent_class', 'operator': 'equals', 'value': create['parent_class']},
        {'id': 'bp_compile', 'description': 'Current Blueprint compiler status', 'command': probe,
         'path': 'compile_status', 'operator': 'equals', 'value': 'BS_UP_TO_DATE'},
        {'id': 'bp_saved', 'description': 'Blueprint package on disk',
         'command': {'id': 'bp_disk', 'action': 'asset.inspect', 'arguments': {'asset': target}},
         'path': 'exists_on_disk', 'operator': 'equals', 'value': True},
    ]
    for i, value in enumerate(components.values()):
        checks.append({'id': f'bp_component_{i}', 'description': 'Exact component and transform',
                       'command': probe, 'path': 'components', 'operator': 'contains', 'value': value})
    missing = coverage_errors(task, checks)
    if missing:
        raise ValueError('; '.join(missing))
    return checks

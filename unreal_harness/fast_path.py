"""Intent schemas and deterministic recipes; execution remains inside TaskAgent."""
import copy
import json
import re
from .action_contract import ACTION_SCHEMAS, check, obj, validate_document

OPERATIONS = {'folder': 'content.create_folder', 'material': 'material.create',
              'material_instance': 'material_instance.set_parameters', 'object_read': 'object.inspect',
              'material_read': 'material.inspect', 'object_edit': 'object.set',
              'graph_append': 'blueprint.graph.add_node'}
READ_OPERATIONS = {'object_read', 'material_read'}
GRAPH_NODE_CLASSES = {'sequence': '/Script/BlueprintGraph.K2Node_ExecutionSequence',
                      'branch': '/Script/BlueprintGraph.K2Node_IfThenElse'}
MATERIAL_FIELDS = {
    'base_color': ['BaseColor', 'RGBA', 'base_color', 'цвет'],
    'metallic': ['Metallic', 'металлик', 'металличность'],
    'roughness': ['Roughness', 'шероховатость'],
}


def assignment_literals(task):
    """Parse explicit name=JSON/name:JSON literals, not natural-language intent."""
    values = {}
    for match in re.finditer(r'\b([A-Za-z_][A-Za-z0-9_]*)\s*[=:]\s*', task):
        try:
            value, _ = json.JSONDecoder().raw_decode(task[match.end():])
            values[match.group(1)] = value
        except ValueError:
            continue
    return values


def intent_schema(task='', read_only=False, *, bind_material_literals=True):
    variants = []
    paths = sorted(literal_paths(task))
    without_paths = task
    for path in paths:
        without_paths = without_paths.replace(path, ' ')
    identifiers = sorted(set(re.findall(r'\b[A-Za-z_][A-Za-z0-9_]*\b', without_paths)))
    quoted = set(re.findall(r'[`"\']([A-Za-z_][A-Za-z0-9_]*)[`"\']', without_paths))
    syntax_words = {'read', 'inspect', 'show', 'list', 'on', 'of', 'the', 'from', 'property', 'properties', 'object', 'only', 'in'}
    property_identifiers = [name for name in identifiers if name in quoted or name.casefold() not in syntax_words]
    edit_properties = sorted(set(re.findall(r'\b(?:property|свойств[оа])\s+[`"\'«]?([A-Za-z_][A-Za-z0-9_]*)', without_paths, re.I)))
    material_values = {}
    if not read_only:
        for field, aliases in MATERIAL_FIELDS.items():
            candidates = literal_candidates(task, aliases)
            if candidates and requested_literal(task, aliases, candidates[0]):
                try:
                    check(candidates[0], ACTION_SCHEMAS[OPERATIONS['material']]['properties'][field], field, allow_refs=False)
                except ValueError:
                    continue
                material_values[field] = candidates[0]
    # A complete typed surface specification cannot be satisfied by a folder
    # or a read. Keep fallback for requests that need more than this recipe.
    material_spec = len(material_values) == len(MATERIAL_FIELDS)
    for operation, action in OPERATIONS.items():
        if read_only and operation not in READ_OPERATIONS or not read_only and operation == 'material_read':
            continue
        if material_spec and operation != 'material':
            continue
        if 'EventGraph' in identifiers and operation != 'graph_append':
            continue
        if operation == 'object_edit' and (not edit_properties or not paths or
                any(not path.startswith('/Game/') or '.' not in path.rsplit('/', 1)[-1] for path in paths)):
            continue
        if operation == 'graph_append' and (not paths or 'EventGraph' not in identifiers or not all(p.startswith('/Game/') for p in paths)):
            continue
        arguments = copy.deepcopy(ACTION_SCHEMAS[action])
        target_key = {'folder': 'path', 'material': 'folder', 'material_instance': 'material_instance',
                      'object_read': 'object', 'material_read': 'material', 'object_edit': 'object',
                      'graph_append': 'blueprint'}[operation]
        if paths:
            arguments['properties'][target_key]['enum'] = paths
        if operation == 'object_read' and property_identifiers:
            arguments['properties']['properties']['items']['enum'] = property_identifiers
        if operation == 'object_edit':
            arguments['properties']['properties'] = {
                'type': 'object', 'minProperties': 1, 'maxProperties': 1,
                'properties': {name: {'type': 'boolean'} for name in edit_properties},
                'additionalProperties': False,
            }
            arguments['properties']['save'] = {'type': 'boolean'}
            arguments['required'].append('save')
        if operation == 'graph_append':
            arguments = obj({'blueprint': {'enum': paths}, 'source_title': {'enum': identifiers},
                             'source_pin': {'enum': identifiers}, 'target_pin': {'enum': identifiers},
                             'kind': {'enum': [kind for kind in GRAPH_NODE_CLASSES if kind in without_paths.casefold()]},
                             'save': {'type': 'boolean'}},
                            ['blueprint', 'source_title', 'source_pin', 'target_pin', 'kind', 'save'])
            if not arguments['properties']['kind']['enum']:
                continue
        # Fast paths cannot infer appearance defaults or choose a new asset name.
        if operation == 'material':
            arguments['required'] = ['folder', 'name', 'base_color', 'metallic', 'roughness']
            if bind_material_literals:
                for field, value in material_values.items():
                    arguments['properties'][field] = dict(arguments['properties'][field], const=value)
        if operation == 'material_instance':
            literals = assignment_literals(task)
            if literals:
                for kind in ('scalar', 'vector', 'static_switch'):
                    item = copy.deepcopy(arguments['properties'][kind]['additionalProperties'])
                    def compatible(value):
                        return (type(value) in (int, float) if kind == 'scalar' else type(value) is bool if kind == 'static_switch'
                                else isinstance(value, list) and len(value) == 4 and all(type(v) in (int, float) for v in value))
                    arguments['properties'][kind] = {'type': 'object', 'properties': {name: dict(copy.deepcopy(item), const=value) for name, value in literals.items() if compatible(value)}, 'additionalProperties': False}
        variants.append({'type': 'object', 'properties': {'operation': {'const': operation}, 'arguments': arguments},
                         'required': ['operation', 'arguments'], 'additionalProperties': False})
    variants.append({'type': 'object', 'properties': {'operation': {'const': 'fallback'}},
                     'required': ['operation'], 'additionalProperties': False})
    return {'oneOf': variants}


def fast_eligible(task):
    if re.search(r'\b(two|два|две|2)\s+(objects?|actors?|объект\w*|актор\w*)', task, re.I):
        return False
    return len(literal_paths(task)) == 1


def literal_paths(task):
    return {m.rstrip('.,;:)') for m in re.findall(r'/(?:Game|Script|Temp)(?:/[^\s`"\'\[\],;()]+)?', task)}


def literal_candidates(task, aliases):
    candidates = []
    for name in aliases:
        for match in re.finditer(r'(?<!\w)' + re.escape(name) + r'(?!\w)\s*(?:[=:]|is\b|равен\b|значение\b)?\s*', task, re.I):
            try:
                value, end = json.JSONDecoder().raw_decode(task[match.end():])
            except ValueError:
                continue
            tail = task[match.end() + end:]
            if re.match(r'(?:\w|\.(?=\S)|,\d|\s+(?:to|на)\b)', tail, re.I):
                continue
            candidates.append(value)
    return candidates


def requested_literal(task, aliases, expected):
    candidates = literal_candidates(task, aliases)
    def same(a, b):
        if isinstance(a, list) and isinstance(b, list):
            return len(a) == len(b) and all(same(x, y) for x, y in zip(a, b))
        if type(a) in (int, float) and type(b) in (int, float):
            return a == b
        return type(a) is type(b) and a == b
    return bool(candidates) and all(same(value, expected) for value in candidates)


def ground_intent(operation, args, task):
    """Generated values must be tied to explicit user data before freezing checks."""
    paths = literal_paths(task)
    if re.search(r'\b(or|или)\b', task, re.I):
        raise ValueError('Ambiguous alternatives require general planning')
    if operation == 'folder' and args['path'] not in paths:
        raise ValueError('Folder path is not explicitly requested')
    if operation == 'material':
        allowed = {'basecolor', 'rgba', 'base_color', 'metallic', 'roughness', 'металлик', 'металличность', 'шероховатость', 'цвет'}
        if any(name.casefold() not in allowed for name in assignment_literals(task)):
            raise ValueError('Additional requested material properties require general planning')
        without_paths = task
        for path in paths:
            without_paths = without_paths.replace(path, ' ')
        if args['folder'] not in paths or not re.search(r'(?<!\w)' + re.escape(args['name']) + r'(?!\w)', without_paths):
            raise ValueError('Material destination/name is not explicitly requested')
        for field, aliases in MATERIAL_FIELDS.items():
            if not requested_literal(task, aliases, args[field]):
                raise ValueError('Material ' + field + ' is not grounded in an explicit user value')
    if operation == 'material_instance':
        if args['material_instance'] not in paths:
            raise ValueError('Material instance target is not explicitly requested')
        for kind in ('scalar', 'vector', 'static_switch'):
            for name, value in args.get(kind, {}).items():
                if not requested_literal(task, [name], value):
                    raise ValueError('Parameter ' + name + ' is not grounded in the original request')
        provided = {name for kind in ('scalar', 'vector', 'static_switch') for name in args.get(kind, {})}
        if not set(assignment_literals(task)) <= provided:
            raise ValueError('Intent omits explicitly requested parameters')
    if operation == 'object_read':
        if args['object'] not in paths or any(not re.search(r'(?<!\w)' + re.escape(name) + r'(?!\w)', task) for name in args['properties']):
            raise ValueError('Read target/properties are not explicitly requested')
    if operation == 'material_read' and args['material'] not in paths:
        raise ValueError('Material read target is not explicitly requested')
    if operation == 'object_edit':
        if 'EventGraph' in task or len(args['properties']) != 1 or args['object'] not in paths or any(not re.search(r'(?<!\w)' + re.escape(name) + r'(?!\w)', task) for name in args['properties']):
            raise ValueError('Edit target/property is not explicitly requested')


def explicit_requirements(task):
    """Conservative coverage guard for explicit paths/names, not intent routing."""
    paths = sorted(path for path in literal_paths(task) if path.startswith('/Game'))
    # Tool names such as level.spawn_actor identify operations, not Unreal objects.
    without_tools = re.sub(r'\b[a-z_]+\.[a-z_]+\b', lambda m: " " if m[0] in ACTION_SCHEMAS else m[0], task)
    names = re.findall(r'\b[A-Za-z][A-Za-z0-9]*_[A-Za-z0-9_]+\b', without_tools)
    names += re.findall(r'(?:\b(?:label|named|actor|object|актор|объект|имя|название))\s+[`"\'«]([^`"\'»\n]{1,128})[`"\'»]', task, re.I)
    if re.search(r'\b(?:two|два|две|2)\s+(?:objects?|actors?|объект\w*|актор\w*)', task, re.I):
        names += [name for name in re.findall(r'[`"\'«]([^`"\'»\n]{1,128})[`"\'»]', task) if not name.startswith('/')]
    pair = re.search(r'\b(?:two|два|две|2)\s+(?:objects?|actors?|объект\w*|актор\w*)\s+([A-Za-z_][A-Za-z0-9_]*)\s*(?:and|и|,)\s*([A-Za-z_][A-Za-z0-9_]*)', task, re.I)
    if pair:
        names.extend(pair.groups())
    return list(dict.fromkeys(paths + names))


def observed_play_actors(history):
    actors = {}
    for entry in history:
        if 'preflight' in entry.get('phase', ''):
            continue
        for reply in (entry.get('result') or {}).get('commands', []):
            if reply.get('action') != 'level.inspect' or not reply.get('success') or reply.get('skipped'):
                continue
            for actor in (reply.get('data') or {}).get('actors', []):
                path = actor.get('path')
                if isinstance(path, str) and path:
                    actors[path] = actor
    return actors


def play_actor_names(actor):
    return {name for name in [actor.get('label'), actor.get('name'), *(actor.get('tags') or [])]
            if isinstance(name, str) and name}


def coverage_errors(task, criteria, observations=()):
    # Descriptions/goals are model claims, never evidence that a target is checked.
    # Query strings are substring filters; they do not assert exact actor identity.
    targets, actor_paths = [], set()
    prefixes = re.findall(r"""(?i:\b(?:prefix|префикс(?:ом|а)?))\s*[:=]?\s*[`"'«]?([A-Za-z][A-Za-z0-9_]*)""", task)
    checked_prefixes = set()
    for criterion in criteria if isinstance(criteria, list) else []:
        if not isinstance(criterion, dict):
            continue
        probe = criterion.get('command', {})
        if not isinstance(probe, dict) or not isinstance(probe.get('arguments', {}), dict):
            continue
        args = probe.get('arguments', {})
        if (probe.get('action') == 'level.inspect' and criterion.get('path') == 'actors'
                and criterion.get('operator') == 'contains' and isinstance(criterion.get('value'), dict)):
            label = criterion['value'].get('label')
            if isinstance(label, str):
                checked_prefixes.update(prefix for prefix in prefixes if label.startswith(prefix))
        target = {k: v for k, v in args.items() if k in {'path', 'object', 'asset', 'material', 'blueprint'}}
        if probe.get('action') == 'gameplay.verify_startup':
            target.update({k: args[k] for k in ('world', 'game_mode', 'pawn') if k in args})
            steps = args.get('steps')
            if isinstance(steps, list):
                target['steps'] = [{key: step[key] for key in ('asset', 'tag', 'target', 'actor_path', 'property') if key in step}
                                   for step in steps if isinstance(step, dict) and step.get('kind') != 'capture_property']
                for step in steps:
                    if not isinstance(step, dict):
                        continue
                    selector = step if step.get('kind') == 'assert_overlap' else step.get('target')
                    if step.get('kind') in {'assert_overlap', 'assert_property', 'assert_property_delta'} and isinstance(selector, dict):
                        path = selector.get('actor_path')
                        if isinstance(path, str):
                            actor_paths.add(path)
        targets.append({'target': target,
                        'field': criterion.get('path'), 'predicate': criterion.get('value')})
    text = json.dumps(targets, ensure_ascii=False)
    actor_names = {name for path, actor in observed_play_actors(observations).items()
                   if path in actor_paths for name in play_actor_names(actor)} if actor_paths else set()
    from .map_choice import map_choice, resolved_text, selected_world_checked
    choice = map_choice(task, observations)
    required = task
    if choice and selected_world_checked(choice, criteria):
        required = resolved_text(task, choice)
    missing = [item for item in explicit_requirements(required)
               if item not in actor_names and item not in checked_prefixes
               and not re.search(r'(?<!\w)' + re.escape(item) + r'(?!\w)', text)]
    if missing:
        return ['Missing checks for explicit requested targets: ' + ', '.join(missing)]
    if re.search(r'\b(two|два|две|2)\s+(objects?|actors?|объект\w*|актор\w*)', task, re.I) and len(criteria) < 2:
        return ['Two requested objects require independent checks for both']
    from .actor_targets import actor_coverage_errors
    return actor_coverage_errors(task, criteria)


def command(action, arguments, ident='fast'):
    return {'id': ident, 'action': action, 'arguments': copy.deepcopy(arguments)}


class Recipe:
    def __init__(self, intent, task, available, read_only=False):
        variant = next((v for v in intent_schema(task, read_only, bind_material_literals=False)['oneOf'] if v['properties']['operation']['const'] == intent.get('operation')), None)
        if not variant:
            raise ValueError('Unknown fast path intent')
        check(intent, variant, 'intent', allow_refs=False)
        self.operation = intent['operation']
        if self.operation == 'fallback':
            raise ValueError('General agent required')
        self.args = copy.deepcopy(intent['arguments'])
        ground_intent(self.operation, self.args, task)
        self.action = OPERATIONS[self.operation]
        self.save_edit = self.args.pop('save', False) if self.operation == 'object_edit' else False
        self.graph_source_guid = None
        if read_only and self.operation not in READ_OPERATIONS:
            raise ValueError('Read-only task')
        if re.search(r'\b(two|два|две|2)\s+(objects?|actors?|объект\w*|актор\w*)', task, re.I):
            raise ValueError('Multiple targets require general planning')
        self.criteria, self.reads = [], []
        self.issued = False
        self.folder_retry = False
        self.folder_retry_used = False
        def criterion(probe, path, value=None, operator='equals'):
            self.criteria.append({'id': 'fast_' + str(len(self.criteria)), 'description': 'Verify requested ' + path,
                                  'command': probe, 'path': path, 'operator': operator,
                                  **({'value': value} if operator not in {'exists', 'present'} else {})})
        if self.operation == 'folder':
            probe = command('content.list', {'path': self.args['path'], 'limit': 1}, 'fast_folder_read')
            self.reads = [probe]
            criterion(probe, 'directory_exists', True)
        elif self.operation == 'material':
            path = self.args['folder'] + '/' + self.args['name']
            self.reads = [command('content.list', {'path': self.args['folder'], 'query': self.args['name'], 'limit': 100})]
            probe = command('material.inspect', {'material': path}, 'fast_material_read')
            for kind, parameter, value in [('scalar', 'Metallic', self.args['metallic']), ('scalar', 'Roughness', self.args['roughness']), ('vector', 'BaseColor', self.args['base_color'])]:
                criterion(probe, kind + '_parameters', {'name': parameter, 'value': value}, 'contains')
            self.args['conflict_mode'] = 'fail'
        elif self.operation == 'material_instance':
            probe = command('material.inspect', {'material': self.args['material_instance']}, 'fast_instance_read')
            self.reads = [probe]
            for kind in ('scalar', 'vector', 'static_switch'):
                for name, value in self.args.get(kind, {}).items():
                    criterion(probe, kind + '_parameters', {'name': name, 'value': value}, 'contains')
            if not self.criteria:
                raise ValueError('No requested parameters')
        elif self.operation == 'material_read':
            probe = command('material.inspect', self.args, 'fast_read_material')
            self.reads = [probe]
            for field in ('scalar_parameters', 'vector_parameters', 'static_switch_parameters'):
                criterion(probe, field, operator='present')
        elif self.operation == 'object_edit':
            probe = command('object.inspect', {'object': self.args['object'], 'properties': list(self.args['properties'])}, 'fast_edit_read')
            self.reads = [probe]
            for field, value in self.args['properties'].items():
                criterion(probe, 'properties.' + field, value)
        elif self.operation == 'graph_append':
            probe = command('blueprint.graph.inspect', {'blueprint': self.args['blueprint'], 'graph': 'EventGraph'}, 'fast_graph_read')
            self.reads = [probe]
            self.graph_edge = {'from': {'title': self.args['source_title'], 'pin': self.args['source_pin']},
                               'to': {'class': GRAPH_NODE_CLASSES[self.args['kind']], 'pin': self.args['target_pin']}}
            criterion(probe, 'connections', self.graph_edge, 'contains')
            criterion(command('blueprint.inspect', {'blueprint': self.args['blueprint']}, 'fast_graph_compile_check'),
                      'compile_status', 'BS_UP_TO_DATE')
        else:
            probe = command('object.inspect', self.args, 'fast_object_read')
            self.reads = [probe]
            for name in self.args['properties']:
                if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name):
                    raise ValueError('Complex reflected property path needs general planning')
                criterion(probe, 'properties.' + name, operator='present')
        missing = coverage_errors(task, self.criteria)
        if missing:
            raise ValueError('; '.join(missing))
        probes = self.reads + [c['command'] for c in self.criteria]
        mutations = self.mutation_commands()
        for cmd in probes:
            validate_document({'commands': [cmd]})
        validate_document({'commands': mutations})
        for cmd in probes + mutations:
            if cmd['action'] not in available:
                raise ValueError('Required action unavailable')

    def mutation_commands(self):
        if self.operation == 'graph_append':
            bp = self.args['blueprint']
            graph = {'blueprint': bp, 'graph': 'EventGraph'}
            node = command(self.action, dict(graph, node_id='new_node', node={'kind': self.args['kind']}), 'fast_add')
            link = command('blueprint.graph.connect', dict(graph, **{
                'from': {'node': self.graph_source_guid or 'unresolved', 'pin': self.args['source_pin']},
                'to': {'node': 'new_node', 'pin': self.args['target_pin']}}), 'fast_link')
            return [node, dict(link, depends_on=['fast_add']),
                    dict(command('blueprint.compile', {'blueprint': bp, 'save': self.args['save']}, 'fast_compile'),
                         depends_on=['fast_link'])]
        commands = [command(self.action, self.args)]
        if self.save_edit:
            commands.append(dict(command('asset.save', {'assets': [self.args['object']]}, 'fast_save'),
                                 depends_on=['fast']))
        return commands

    def preparation(self, task):
        return {'status': 'ready', 'goal': task, 'criteria': copy.deepcopy(self.criteria)}

    def step(self, context):
        if context['phase'] == 'research':
            return {'status': 'act', 'reason': 'Inspect exact requested target', 'commands': copy.deepcopy(self.reads)}
        if context['phase'] != 'action' or (context.get('recovery') and not (self.folder_retry or self.folder_retry_used)):
            return None
        if (self.issued and not self.folder_retry) or self.operation in READ_OPERATIONS:
            return {'status': 'finish', 'reason': 'Run independent host checks', 'commands': []}
        history = context.get('history', [])
        latest = next((h['result'] for h in reversed(history) if h.get('phase') in {'research', 'reconcile', 'recovery_inspect'}), {})
        results = latest.get('commands', [])
        if not latest.get('success') or len(results) != len(self.reads):
            return None
        data = results[0].get('data', {})
        if self.operation == 'object_edit' and any(type(data.get('properties', {}).get(field)) is not bool for field in self.args['properties']):
            return None
        if self.operation == 'graph_append':
            from .verification import equivalent
            sources = [node for node in data.get('nodes', []) if node.get('title') == self.args['source_title']]
            if (len(sources) != 1 or not sources[0].get('guid') or
                    not any(p.get('name') == self.args['source_pin'] and p.get('direction') == 'output' and not p.get('linked_to')
                            for p in sources[0].get('pins', [])) or
                    any(equivalent(edge, self.graph_edge) for edge in data.get('connections', []))):
                return None
            self.graph_source_guid = sources[0]['guid']
        if self.operation == 'material_instance':
            from .acceptance import evaluate_criteria
            if all(c['success'] for c in evaluate_criteria(self.criteria, [latest] * len(self.criteria))):
                return {'status': 'finish', 'reason': 'Requested instance values already match; verify', 'commands': []}
        if self.operation == 'folder' and data.get('directory_exists') is True:
            return {'status': 'finish', 'reason': 'Folder already exists; verify', 'commands': []}
        if self.folder_retry:
            # A fresh exact read has confirmed absence after a known failure.
            if self.operation != 'folder' or data.get('directory_exists') is not False:
                return None
            self.args['conflict_mode'] = 'reuse'
            self.folder_retry, self.folder_retry_used = False, True
        if self.operation == 'material' and (data.get('truncated') or any(str(p).split('.')[0] == self.args['folder'] + '/' + self.args['name'] for p in data.get('assets', []))):
            return None
        if self.operation == 'material_instance':
            if data.get('class') != '/Script/Engine.MaterialInstanceConstant':
                return None
            for kind in ('scalar', 'vector', 'static_switch'):
                known = {p['name'] for p in data.get(kind + '_parameters', [])}
                if not set(self.args.get(kind, {})) <= known:
                    return None
        self.issued = True
        return {'status': 'act', 'reason': 'Apply verified intent recipe', 'commands': self.mutation_commands()}

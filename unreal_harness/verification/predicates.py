"""Result-type compatibility and lossless projection repair before criteria freeze."""
import copy
from ..unreal.contracts import action_contract
from ..unreal.contracts.action_contract import check


def contains_graph_connection(graph, expected):
    """Follow only engine conversions which preserve every input numeric value."""
    from .checks import equivalent
    if not isinstance(expected, dict) or set(expected) != {'from', 'to'}:
        return False
    if not all(isinstance(expected[key], dict) and expected[key] for key in ('from', 'to')):
        return False
    conversions = {
        'Conv_IntToDouble': 'InInt', 'Conv_IntToInt64': 'InInt',
        'Conv_FloatToDouble': 'InFloat',
    }
    nodes = {node.get('guid'): node for node in graph.get('nodes', []) if isinstance(node, dict)}
    edges = [edge for edge in graph.get('connections', []) if isinstance(edge, dict)
             and isinstance(edge.get('from'), dict) and isinstance(edge.get('to'), dict)]
    pending = [edge for edge in edges if equivalent(edge['from'], expected['from'])]
    visited = set()
    while pending:
        edge = pending.pop()
        target = edge['to']
        if equivalent(target, expected['to']):
            return True
        guid = target.get('guid')
        if not guid or guid in visited:
            continue
        visited.add(guid)
        node = nodes.get(guid, {})
        input_name = conversions.get(node.get('function_name'))
        if (not input_name or target.get('pin') != input_name
                or node.get('owner_class') != '/Script/Engine.KismetMathLibrary'
                or node.get('class') != '/Script/BlueprintGraph.K2Node_CallFunction'):
            continue
        pins = node.get('pins', [])
        values = [p for p in pins if p.get('name') != 'self']
        if (len(values) != 2 or not any(p.get('name') == input_name and p.get('direction') == 'input' for p in values)
                or not any(p.get('name') == 'ReturnValue' and p.get('direction') == 'output' for p in values)):
            continue
        pending.extend(e for e in edges if e['from'].get('guid') == guid and e['from'].get('pin') == 'ReturnValue')
    return False


def result_hints(schema, prefix='', depth=0):
    """Compact path/type hints; [] denotes a numeric index, never JSONPath."""
    kind = schema.get('type', 'dynamic')
    hints = {prefix: kind} if prefix else {}
    if depth < 3 and kind == 'object':
        for name, child in schema.get('properties', {}).items():
            hints.update(result_hints(child, (prefix + '.' if prefix else '') + name, depth + 1))
    elif depth < 3 and kind == 'array':
        hints.update(result_hints(schema.get('items', {}), prefix + '[]', depth + 1))
    return hints


def result_field(action, path, result_schemas=None):
    schema = (result_schemas or {}).get(action) or action_contract.ACTION_METADATA.get(action, {}).get('result_schema', {})
    parent, key = None, None
    for part in path.split('.') if path else []:
        parent, key = schema, part
        kind = schema.get('type')
        if kind == 'object':
            if part in schema.get('properties', {}):
                schema = schema['properties'][part]
            elif isinstance(schema.get('additionalProperties'), dict):
                schema = schema['additionalProperties']
            elif schema.get('additionalProperties') is False:
                raise ValueError('Unknown result field: ' + path)
            else:
                return {}, parent, key
        elif kind == 'array' and part.isdigit():
            if int(part) >= schema.get('maxItems', float('inf')):
                raise ValueError('Result index outside schema bounds: ' + path)
            schema = schema.get('items', {})
        elif kind is None:
            return {}, parent, key
        else:
            raise ValueError('Cannot traverse a scalar result field: ' + path)
    return schema, parent, key


def subset_schema(schema):
    if isinstance(schema, list):
        return [subset_schema(v) for v in schema]
    if not isinstance(schema, dict):
        return schema
    result = {k: subset_schema(v) for k, v in schema.items() if k != 'required'}
    # JSON numeric comparisons allow 2.0 to match an integer result 2.
    if result.get('type') == 'integer':
        result['type'] = 'number'
    return result


def normalize_projections(preparation, record=None, result_schemas=None):
    for criterion in preparation.get('criteria', []) if isinstance(preparation, dict) and isinstance(preparation.get('criteria'), list) else []:
        if not isinstance(criterion, dict):
            continue
        path = criterion.get('path')
        command = criterion.get('command', {})
        if not isinstance(path, str) or not isinstance(command, dict):
            continue
        if criterion.get('operator') == 'contains':
            try:
                schema, _, _ = result_field(command.get('action'), path, result_schemas)
                candidates = []
                def find_arrays(current, prefix, depth=0):
                    if depth > 2 or current.get('type') != 'object':
                        return
                    for name, child in current.get('properties', {}).items():
                        candidate = (prefix + '.' if prefix else '') + name
                        if child.get('type') == 'array':
                            try:
                                check(criterion.get('value'), subset_schema(child.get('items', {})), 'collection item', allow_refs=False)
                            except ValueError:
                                continue
                            candidates.append(candidate)
                        elif child.get('type') == 'object':
                            find_arrays(child, candidate, depth + 1)
                find_arrays(schema, path)
                if len(candidates) == 1:
                    criterion['path'] = candidates[0]
                    if record:
                        record({'kind': 'model_normalization', 'criterion_id': criterion.get('id'),
                                'comparison_projection': {'from': path, 'to': candidates[0]},
                                'preserved_value': copy.deepcopy(criterion.get('value'))})
            except ValueError:
                pass
            continue
        if criterion.get('operator') != 'equals' or not isinstance(criterion.get('value'), dict):
            continue
        try:
            schema, parent, key = result_field(command.get('action'), path, result_schemas)
            if schema.get('type') in (None, 'object') or not parent or parent.get('type') != 'object' or key not in criterion['value']:
                continue
            # Every expected constraint must remain; never drop class/name/value.
            check(criterion['value'], subset_schema(parent), 'comparison parent', allow_refs=False)
        except ValueError:
            continue
        corrected = path.rsplit('.', 1)[0] if '.' in path else ''
        criterion['path'] = corrected
        if record:
            record({'kind': 'model_normalization', 'criterion_id': criterion.get('id'),
                    'comparison_projection': {'from': path, 'to': corrected}, 'preserved_value': copy.deepcopy(criterion['value'])})


def validate_comparison_type(criterion, result_schemas=None):
    if criterion.get('compare_to'):
        # The other read supplies the expected value at evaluation time.
        result_field(criterion['command']['action'], criterion['path'], result_schemas)
        return
    schema, _, _ = result_field(criterion['command']['action'], criterion['path'], result_schemas)
    kind, operator = schema.get('type'), criterion['operator']
    if operator == 'contains':
        if kind is not None and kind != 'array':
            raise ValueError('contains requires an array result; ' + criterion['path'] + ' is ' + kind)
        schema = schema.get('items', {})
    elif operator in {'gte', 'lte'}:
        if kind is not None and kind not in {'integer', 'number'}:
            raise ValueError('Numeric comparison requires a numeric result field: ' + criterion['path'])
        return
    elif operator in {'exists', 'present'}:
        return
    if operator in {'equals', 'contains'}:
        check(criterion.get('value'), subset_schema(schema), 'Expected value at ' + criterion['path'], allow_refs=False)


def incompatible_subsets(left, right):
    if isinstance(left, dict) and isinstance(right, dict):
        return any(incompatible_subsets(left[key], right[key]) for key in left.keys() & right.keys())
    return left != right


def comparison_conflicts(criteria):
    """Reject contradictory equals predicates on the same isolated read field."""
    import json
    seen, issues = {}, []
    for criterion in criteria:
        if not isinstance(criterion, dict) or criterion.get('operator') != 'equals' or criterion.get('compare_to'):
            continue
        command = criterion.get('command', {})
        if not isinstance(command, dict):
            continue
        key = (command.get('action'), json.dumps(command.get('arguments', {}), sort_keys=True), criterion.get('path'))
        for previous in seen.get(key, []):
            if incompatible_subsets(previous.get('value'), criterion.get('value')):
                issues.append({'id': criterion.get('id'), 'error':
                    'Contradictory equals criteria ' + str(previous.get('id')) + ' and ' + str(criterion.get('id')) +
                    ' require different values at the same read/path. For unordered objects use contains on the collection with each exact identity; alternatively inspect each identity with its own filter. Preserve every required object and predicate.'})
        seen.setdefault(key, []).append(criterion)
    return issues

"""Preserve a locally authoritative contract across provider response formats."""
import copy
import json
import re


def schema_keywords(schema):
    """Collect constraint names only at schema nodes, never field names or literals."""
    if not isinstance(schema, dict):
        return set()
    result = set(schema)
    for key in ('properties', 'patternProperties', '$defs', 'definitions', 'dependentSchemas'):
        for child in schema.get(key, {}).values():
            result.update(schema_keywords(child))
    for key in ('items', 'additionalProperties', 'contains', 'not', 'if', 'then', 'else', 'propertyNames'):
        result.update(schema_keywords(schema.get(key)))
    for key in ('anyOf', 'allOf', 'oneOf', 'prefixItems'):
        for child in schema.get(key, []):
            result.update(schema_keywords(child))
    return result


def schema_rejection_features(detail, *, optional_fields=False):
    """Classify explicit dialect constraints without treating API failures as schema errors."""
    lower = detail.lower()
    features = set()
    if optional_fields and 'required' in lower and any(term in lower for term in (
            'every key', 'all properties', 'all keys', 'each property')):
        features.add('object:optional_fields')
    for key in re.findall(r"""['"]([a-zA-Z$][a-zA-Z0-9$]*)['"] is not permitted""", detail):
        features.add('keyword:' + key)
    if "schema of 'type: \"object\"'" in lower:
        features.add('root:non_object')
    return features


def provider_schema(schema):
    """Project exclusive alternatives to the common structured-output dialect.

    The wire grammar is a superset. The original schema remains authoritative
    for local validation, including exactly-one semantics. Literal JSON values
    inside const, enum, examples and defaults are never interpreted as schemas.
    """
    if not isinstance(schema, dict):
        return copy.deepcopy(schema)
    result = copy.deepcopy(schema)
    for key in ('properties', '$defs', 'definitions', 'patternProperties'):
        if isinstance(schema.get(key), dict):
            result[key] = {name: provider_schema(value) for name, value in schema[key].items()}
    for key in ('items', 'additionalProperties', 'not', 'if', 'then', 'else', 'contains'):
        if isinstance(schema.get(key), dict):
            result[key] = provider_schema(schema[key])
    for key in ('anyOf', 'allOf', 'prefixItems'):
        if isinstance(schema.get(key), list):
            result[key] = [provider_schema(branch) for branch in schema[key]]
    if isinstance(schema.get('oneOf'), list):
        alternatives = {'anyOf': [provider_schema(branch) for branch in schema['oneOf']]}
        result.pop('oneOf')
        if 'anyOf' in result:
            result.setdefault('allOf', []).append(alternatives)
        else:
            result.update(alternatives)
    return result


def typed_schema(schema):
    """Add redundant literal types without changing optional-field semantics."""
    if isinstance(schema, list):
        return [typed_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    result = copy.deepcopy(schema)
    for key in ('properties', '$defs', 'definitions'):
        if isinstance(result.get(key), dict):
            result[key] = {name: typed_schema(value) for name, value in result[key].items()}
    for key in ('items', 'additionalProperties', 'not'):
        if isinstance(result.get(key), dict):
            result[key] = typed_schema(result[key])
    for key in ('anyOf', 'oneOf', 'allOf'):
        if key in result:
            result[key] = [typed_schema(branch) for branch in result[key]]
    if 'type' not in result:
        literals = [result['const']] if 'const' in result else result.get('enum', [])
        types = {('null' if v is None else 'boolean' if isinstance(v, bool) else
                  'integer' if isinstance(v, int) else 'number' if isinstance(v, float) else
                  'string' if isinstance(v, str) else 'array' if isinstance(v, list) else 'object')
                 for v in literals}
        if len(types) == 1:
            result['type'] = next(iter(types))
    return result


def has_optional_fields(schema):
    """Find object contracts incompatible with providers requiring every key."""
    if not isinstance(schema, dict):
        return False
    fields = schema.get('properties', {})
    if set(fields).difference(schema.get('required', [])):
        return True
    return (any(has_optional_fields(value) for key in ('properties', '$defs', 'definitions')
                for value in schema.get(key, {}).values())
            or any(has_optional_fields(schema.get(key)) for key in ('items', 'additionalProperties', 'not'))
            or any(has_optional_fields(item) for key in ('oneOf', 'anyOf', 'allOf')
                   for item in schema.get(key, [])))


def attach_contract(messages, schema):
    """Protect the output grammar when JSON mode only guarantees syntax."""
    if not messages:
        return
    content = '\nRequired output JSON Schema: ' + json.dumps(shared_schema(schema), separators=(',', ':'))
    if messages[0].get('role') == 'system':
        messages[0]['content'] += content
    else:
        messages.insert(0, {'role': 'system', 'content': content.lstrip()})


def shared_schema(schema):
    """Share repeated subcontracts without dropping nested argument constraints."""
    def constraints(node):
        if isinstance(node, dict):
            return {k: (v if k in ('const', 'enum') else
                        {name: constraints(value) for name, value in v.items()}
                        if k in ('properties', '$defs', 'definitions', 'patternProperties') and isinstance(v, dict)
                        else constraints(v))
                    for k, v in node.items() if k not in ('description', 'title', 'examples', 'default')}
        return [constraints(v) for v in node] if isinstance(node, list) else node
    schema = constraints(schema)
    counts = {}
    def is_schema(node):
        return (isinstance(node.get('type'), (str, list))
                or isinstance(node.get('anyOf'), list) or isinstance(node.get('oneOf'), list)
                or isinstance(node.get('$ref'), str))
    def visit(node):
        if isinstance(node, dict):
            key = json.dumps(node, sort_keys=True, separators=(',', ':'))
            if is_schema(node) and len(key) > 160:
                counts[key] = counts.get(key, 0) + 1
            for field, value in node.items():
                if field not in ('const', 'enum'):
                    visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)
    visit(schema)
    definitions = {}
    names = {}
    reserved = set(schema.get('$defs', {}))
    def rewrite(node, root=False):
        if isinstance(node, dict):
            key = json.dumps(node, sort_keys=True, separators=(',', ':'))
            if not root and counts.get(key, 0) > 1:
                if key not in names:
                    name = 'shared_' + str(len(names))
                    while name in reserved:
                        name += '_'
                    names[key] = name
                    definitions[name] = rewrite(node, True)
                return {'$ref': '#/$defs/' + names[key]}
            return {k: v if k in ('const', 'enum') else rewrite(v) for k, v in node.items()}
        return [rewrite(v) for v in node] if isinstance(node, list) else node
    result = rewrite(schema, True)
    if definitions:
        result['$defs'] = {**result.get('$defs', {}), **definitions}
    return result

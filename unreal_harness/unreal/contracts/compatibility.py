"""Negotiate live action schemas before model planning or mutations."""
import copy
import re

from .action_contract import CONTRACT_FINGERPRINT, CONTRACT_VERSION, check, describe_contract, recipe_commands


def validate_runtime(capabilities):
    if not isinstance(capabilities, dict):
        raise ValueError("Invalid runtime capabilities")
    engine = capabilities.get("engine_version")
    if engine is not None and (not isinstance(engine, str) or not re.match(r"^5\.8(?:[.\-]|$)", engine)):
        raise ValueError("Unsupported Unreal runtime: {}; expected 5.8".format(engine))
    contract = capabilities.get("contract_version")
    if contract is not None and contract != CONTRACT_VERSION:
        raise ValueError("Runtime contract {} differs from host {}; update the installed runtime".format(contract, CONTRACT_VERSION))


def runtime_catalog(capabilities, names, describe):
    """Keep the locally supported overlap when a versioned runtime has a different schema."""
    validate_runtime(capabilities)
    catalog = describe_contract(names)
    bridge = capabilities.get('graph_bridge') or {}
    kinds = bridge.get('node_kinds') if isinstance(bridge, dict) else None
    narrowed = False
    if isinstance(kinds, list):
        for meta in catalog:
            fields = meta['arguments_schema']['properties']
            if meta['name'] == 'blueprint.graph.add_node':
                variants = fields['node']['anyOf']
                allowed = [s for s in variants if s['properties']['kind']['const'] in kinds]
                narrowed |= len(allowed) != len(variants)
                fields['node']['anyOf'] = allowed
            elif meta['name'] == 'graph.describe_node':
                choices = fields['kind']['enum']
                fields['kind']['enum'] = [name for name in choices if name in kinds]
                narrowed |= len(choices) != len(fields['kind']['enum'])
        catalog = [m for m in catalog if
                   (m['name'] != 'graph.describe_node' or m['arguments_schema']['properties']['kind']['enum'])
                   and (m['name'] != 'blueprint.graph.add_node' or m['arguments_schema']['properties']['node']['anyOf'])]
    if capabilities.get('behavior_bridge_available') is False:
        for meta in catalog:
            if meta['name'] == 'gameplay.verify_startup':
                items = meta['arguments_schema']['properties']['steps']['items']
                items['anyOf'] = [v for v in items['anyOf'] if v['properties']['kind']['const']
                                  not in {'invoke_event', 'assert_widget'}]
                narrowed = True
    local_schemas = {m['name']: m['arguments_schema'] for m in catalog} if narrowed else None
    fingerprint = capabilities.get('contract_fingerprint')
    can_describe = names is not None and 'system.describe_actions' in names
    if fingerprint == CONTRACT_FINGERPRINT:
        return catalog, local_schemas
    # Transport adapters without live version/discovery metadata retain their declared catalog.
    if not can_describe and fingerprint is None and not any(k in capabilities for k in ('engine_version', 'contract_version')):
        return catalog, local_schemas
    if not can_describe:
        raise ValueError('Runtime schema discovery is unavailable; update the installed runtime')
    response = describe()
    commands = response.get('commands')
    entry = commands[0] if isinstance(commands, list) and len(commands) == 1 else None
    data = entry.get('data') if isinstance(entry, dict) and entry.get('id') == 'describe' and entry.get('success') is True else None
    if (response.get('success') is not True or not isinstance(data, dict)
            or data.get('contract_version') != CONTRACT_VERSION
            or (fingerprint is not None and data.get('contract_fingerprint') != fingerprint)
            or not isinstance(data.get('actions'), list)):
        raise ValueError('Could not confirm the live action schemas; update the installed runtime')
    live = {}
    for definition in data['actions']:
        name = definition.get('name') if isinstance(definition, dict) else None
        if not isinstance(name, str) or name in live:
            raise ValueError('Invalid live action catalog; update the installed runtime')
        live[name] = definition

    compatible = []
    missing = set(names) - live.keys()
    if missing:
        raise ValueError('Live action catalog omitted advertised actions; update the installed runtime')
    for meta in catalog:
        remote = live[meta['name']]
        local = meta['arguments_schema']
        remote_args = remote.get('arguments_schema')
        if meta['name'] == 'blueprint.edit':
            local, remote_args = _shared_operations(local, remote_args)
        if meta['name'] == 'gameplay.verify_startup':
            local, remote_args = _shared_operations(local, remote_args, 'steps')
        if meta['name'] == 'asset.duplicate' and isinstance(remote_args, dict):
            fields = remote_args.get('properties')
            if isinstance(fields, dict) and fields.get('source') in local['properties']['source']['anyOf']:
                local = copy.deepcopy(local)
                local['properties']['source'] = fields['source']
        schema = _shared_arguments(local, remote_args)
        if schema is None or remote.get('mutates', remote.get('mutating')) is not meta['mutates']:
            continue
        if schema != meta['arguments_schema']:
            meta['description'] = 'Use only the arguments shown for this action. The installed runtime supports a different schema.'
            meta.pop('usage', None)
            example = meta.get('example')
            if example:
                try:
                    check(example['arguments'], schema, meta['name'], allow_refs=False)
                except ValueError:
                    meta.pop('example', None)
        meta['arguments_schema'] = schema
        remote_result = remote.get('result_schema', {})
        if isinstance(remote_result, dict):
            meta['result_schema'] = copy.deepcopy(remote_result)
        compatible.append(meta)
    if not any(not meta['name'].startswith('system.') for meta in compatible):
        raise ValueError('No compatible project actions were discovered; update the installed runtime')
    schemas = {meta['name']: meta['arguments_schema'] for meta in compatible}
    return compatible, schemas


def _shared_operation(left, right):
    if left == right:
        return left
    if not isinstance(right, dict) or not isinstance(right.get('properties'), dict):
        return None
    if left['properties']['operation'] != right['properties'].get('operation'):
        return None
    left, right = copy.deepcopy(left), copy.deepcopy(right)
    for key, field in left['properties'].items():
        other = right['properties'].get(key)
        if (isinstance(other, dict) and set(field) == set(other) == {'enum'}
                and isinstance(other['enum'], list)):
            common = [value for value in field['enum'] if value in other['enum']]
            if not common:
                return None
            field['enum'] = other['enum'] = common
    return _shared_arguments(left, right)


def _shared_operations(local, remote, field='operations'):
    """Intersect compatible operation variants, preserving all array constraints."""
    try:
        local_items = local['properties'][field]['items']
        remote_items = remote['properties'][field]['items']
        variants = remote_items['anyOf']
    except (KeyError, TypeError):
        return local, remote
    if not isinstance(variants, list):
        return local, remote
    shared = []
    for variant in local_items['anyOf']:
        for candidate in variants:
            if field == 'steps':
                common = variant if variant == candidate else None
            else:
                common = _shared_operation(variant, candidate)
            if common is not None:
                shared.append(common)
                break
    if not shared:
        return local, remote
    local, remote = copy.deepcopy(local), copy.deepcopy(remote)
    for schema in (local, remote):
        schema['properties'][field]['items']['anyOf'] = shared
    return local, remote


def _shared_arguments(local, remote):
    """Retain shared optional fields, and withhold actions with other structural changes."""
    if not isinstance(remote, dict) or not isinstance(remote.get('properties'), dict):
        return None
    local_shape = {key: value for key, value in local.items() if key != 'properties'}
    remote_shape = {key: value for key, value in remote.items() if key != 'properties'}
    if local_shape != remote_shape:
        return None
    local_fields, remote_fields = local['properties'], remote['properties']
    common = local_fields.keys() & remote_fields.keys()
    required = set(local.get('required', ()))
    for alternative in local.get('oneOf', []) + local.get('anyOf', []):
        required.update(alternative.get('required', []))
        required.update(alternative.get('properties', {}))
    if required - common or any(local_fields[key] != remote_fields[key] for key in common):
        return None
    return dict(local_shape, properties={key: value for key, value in local_fields.items() if key in common})


def validate_runtime_commands(commands, schemas):
    if schemas is None:
        return
    for command in commands:
        action = command['action']
        if action not in schemas:
            raise ValueError(action + ' is unavailable in the live action schema; update the installed runtime')
        try:
            check(command.get('arguments', {}), schemas[action], action)
        except ValueError as exc:
            raise ValueError(str(exc) + '; update the installed runtime to use this command') from exc
        if action in {'recipe.execute', 'recipe.validate'}:
            validate_runtime_commands(recipe_commands(command['arguments']['recipe']), schemas)

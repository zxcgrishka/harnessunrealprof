"""Translate Unreal tasks, engine schemas and observations to planner requests."""
from __future__ import annotations
import json
import os
import time
import math
import copy
from email.utils import parsedate_to_datetime
from typing import Any, Dict, Optional
from urllib.error import HTTPError, URLError
from ..providers.errors import PlanningFailure, ProviderError
from ..providers.transport import OpenAITransport, connection_settings, list_models, model_info
from .contracts.action_contract import ActionValidationError, validate_document, describe_contract, check, is_mutating, references, ACTION_METADATA, CONDITION_SCHEMA, PLAY_STEP, obj, arr
from ..verification.acceptance import PREPARATION_SCHEMA, validate_preparation, validate_criteria
from .guidance import GUIDE, GUIDE_VERSION, enrich_catalog, tool_directory, examples_for, selection_requested, workflow_guidance, resolve_known_help
from .protocol import step_schema, adapt_step, validate_step, normalize_numeric_criteria, criteria_errors, observed_actor_classes
from ..providers.profile import profile as validate_profile
from ..context.catalog_budget import catalog_limit, select_catalog
from ..prompts import prompt
from .blueprint.behavior_ir import BEHAVIOR_GUIDE, BEHAVIOR_SCHEMA
from ..planning.decision_review import allowed_catalog
from ..providers.response import final_object, ResponseError
from ..policy import read_catalog, requests_play_verification
from ..verification.predicates import normalize_projections, result_hints
from .contracts.catalog import AUTHORING_GROUPS, authoring_contracts, resolve_selection, capability_view, preferred_actions
from .contracts.identity import command_key
from ..security import signature
from ..recovery.strategies import RecoveryStopped
from ..diagnostics.observability import summarize_previous_task
from .scene.actor_targets import actor_target, editor_only_request

AUTHORING_GAPS = {
    'mesh_authoring': 'The registered tools cannot generate new mesh geometry or a skeleton from text.',
    'animation_authoring': 'The registered tools cannot generate new animation keyframes from text.',
}


class ActionSelection(set):
    def __init__(self, actions, missing_capability=None, *, playable=False, spatial=False):
        super().__init__(actions)
        self.missing_capability = missing_capability
        self.playable = playable
        self.spatial = spatial


class CriteriaResponseError(ProviderError):
    def __init__(self, issues):
        self.issues = issues
        super().__init__("Invalid acceptance criteria: " + json.dumps(issues, ensure_ascii=False))


def command_schema(names, metadata=None):
    if not names:
        raise ProviderError("Cannot build a command schema without available actions")
    schema = {"type": "object", "properties": {
        "id": {"type": "string", "minLength": 1},
        "action": {"type": "string", "enum": sorted(names)}, "arguments": {"type": "object"},
        "depends_on": {"type": "array", "items": {"type": "string", "minLength": 1}},
        "condition": copy.deepcopy(CONDITION_SCHEMA), "recipe_id": {"type": "string", "minLength": 1},
        "conflict_mode": {"enum": ["fail", "reuse", "update"]}},
        "required": ["id", "action", "arguments"], "additionalProperties": False}
    if metadata is not None:
        variants = []
        for meta in metadata:
            if meta["name"] not in names:
                continue
            variant = copy.deepcopy(schema)
            variant["properties"]["action"] = {"enum": [meta["name"]]}
            variant["properties"]["arguments"] = meta["arguments_schema"]
            variants.append(variant)
        return {"oneOf": variants}
    return schema


def probe_command_schema(probes):
    command = copy.deepcopy(command_schema({m['name'] for m in probes}, probes))
    for variant in command['oneOf']:
        variant['properties'] = {key: value for key, value in variant['properties'].items()
                                 if key in {'id', 'action', 'arguments'}}
        # conflict_mode is injected for recipe expansion, but isolated probes
        # neither expand recipes nor resolve destination conflicts.
        variant['properties']['arguments'].get('properties', {}).pop('conflict_mode', None)
    return command


def preparation_schemas(probes, require_concrete=False):
    """Share command definitions while typing each comparison operator's value."""
    client = copy.deepcopy(PREPARATION_SCHEMA)
    command = command_schema({m['name'] for m in probes}, probes)
    client['properties']['criteria']['items']['properties']['command'] = command
    wire = copy.deepcopy(client)
    base = wire['properties']['criteria']['items']
    # Keep the full path grammar in client validation.
    base['properties']['path'] = {'type': 'string', 'pattern': r'^(\w+(\.\w+)*)?$'}
    base['properties']['compare_to']['properties']['path'] = {'type': 'string'}
    reads = [meta for meta in probes if meta['name'] != 'gameplay.verify_startup']
    play = [meta for meta in probes if meta['name'] == 'gameplay.verify_startup']
    variants = []
    for operator in base['properties']['operator']['enum'] if reads else ():
        variant = copy.deepcopy(base)
        variant['properties']['command'] = {'$ref': '#/$defs/probe_command'}
        variant['properties']['operator'] = {'const': operator}
        if operator in {'gte', 'lte'}:
            variant['properties']['value'] = {'type': 'number'}
        if require_concrete and operator in {'exists', 'present'}:
            variant['properties']['path'] = dict(variant['properties']['path'], minLength=1)
        if operator not in {'exists', 'present'}:
            variant['required'].append('value')
        variant['properties'].pop('compare_to', None)
        variants.append(variant)
    # Criteria execute unconditional isolated reads: dependency/recipe/condition
    # fields cannot be used here. Keep their schemas only in the full client
    # contract, rather than repeating unusable fields for every probe.
    wire['$defs'] = {'probe_command': probe_command_schema(reads)} if reads else {}
    if play:
        variant = copy.deepcopy(base)
        variant['properties'].update(
            command=probe_command_schema(play), path={'const': 'game_mode'},
            operator={'const': 'equals'}, value={'type': 'string', 'pattern': '^/'},
        )
        variant['required'].append('value')
        variants.append(variant)
    if reads:
        relation = copy.deepcopy(base)
        relation['properties'].update(command={'$ref': '#/$defs/probe_command'},
                                      operator={'enum': ['equals', 'contains', 'gte', 'lte']})
        relation['properties'].pop('value')
        relation['required'].append('compare_to')
        variants.append(relation)
    wire['properties']['criteria']['items'] = {'oneOf': variants}
    return wire, client


def play_criterion(arguments):
    return {
        "id": "play", "description": "Verify requested behavior in Play",
        "command": {"id": "play", "action": "gameplay.verify_startup", "arguments": arguments},
        "path": "game_mode", "operator": "equals", "value": arguments["game_mode"],
    }


def assign_missing_command_ids(commands):
    """Assign bookkeeping IDs without accidentally satisfying an unresolved reference."""
    if not isinstance(commands, list):
        return []
    reserved = {c["id"] for c in commands if isinstance(c, dict) and isinstance(c.get("id"), str)}
    for command in commands:
        if not isinstance(command, dict):
            continue
        deps = command.get("depends_on", [])
        if isinstance(deps, list):
            reserved.update(dep for dep in deps if isinstance(dep, str))
        reserved.update(ref.split(".", 1)[0] for ref in references(command.get("arguments", {})))
        condition = command.get("condition")
        if isinstance(condition, dict) and isinstance(condition.get("ref"), str):
            reserved.add(condition["ref"].split(".", 1)[0])
    assigned = []
    for index, command in enumerate(commands, 1):
        if isinstance(command, dict) and ("id" not in command or command["id"] == ""):
            identifier = "command_" + str(index)
            while identifier in reserved:
                identifier += "_"
            reserved.add(identifier)
            command["id"] = identifier
            assigned.append({"index": index - 1, "id": identifier})
    return assigned


def landscape_overview(records):
    """Preserve world coverage when a large terrain actor page is sampled."""
    proxies = [item for item in records if isinstance(item, dict)
               and item.get('class') == '/Script/Landscape.LandscapeStreamingProxy']
    if len(proxies) < 12:
        return None
    boxes = []
    for item in proxies:
        bounds = item.get('bounds')
        if not isinstance(bounds, dict):
            continue
        origin, extent = bounds.get('origin'), bounds.get('extent')
        if not all(isinstance(v, list) and len(v) == 3 for v in (origin, extent)):
            continue
        if not all(type(v) in (int, float) and math.isfinite(v) for v in origin + extent) or any(v < 0 for v in extent):
            continue
        boxes.append(([o - e for o, e in zip(origin, extent)],
                      [o + e for o, e in zip(origin, extent)]))
    result = {'class': '/Script/Landscape.LandscapeStreamingProxy', 'count': len(proxies),
              'bounds_count': len(boxes),
              'notice': 'Aggregate actor bounds in Unreal world units, not surface heights or proof of a free building site. Use a focused query for exact actors; full records remain in the archive.'}
    if boxes:
        result['world_bounds'] = {'min': [min(box[0][i] for box in boxes) for i in range(3)],
                                  'max': [max(box[1][i] for box in boxes) for i in range(3)]}
    return result


def compact_observations(value, depth=0, limit=4, key="", targets=()):
    """Bound evidence sent to small-context models; full data stays in the audit."""
    from .blueprint.context import compact_graph
    graph = compact_graph(value)
    if graph is not None:
        return graph
    # Numbers/tuples and protocol arrays are values, not pages of search hits.
    # In particular, reducing a context budget must never split xyz/rgba or
    # discard sibling command responses from a multi-tool discovery batch.
    if isinstance(value, list) and (all(not isinstance(v, (dict, list)) for v in value)
                                    and len(value) <= 16):
        return copy.deepcopy(value)
    if isinstance(value, list) and key in {'commands', 'errors', 'changed_objects', 'selected_indices'}:
        return [compact_observations(v, depth + 1, limit, key, targets) for v in value]
    if depth > 10:
        return {"truncated": True, "reason": "depth limit; inspect target again"}
    if isinstance(value, list) and key not in {'actors', 'assets', 'items', 'classes', 'factories', 'components', 'nodes', 'scalar_parameters', 'vector_parameters', 'static_switch_parameters'}:
        if len(value) > 64:
            return {'value_type': 'array', 'length': len(value), 'truncated': True,
                    'preview': [compact_observations(v, depth + 1, limit, key, targets) for v in value[:limit]],
                    'details_available': 'Recall the full archive event/field with offset; this preview is not the original value.'}
        return [compact_observations(v, depth + 1, limit, key, targets) for v in value]
    if isinstance(value, list):
        from ..diagnostics.observability import relevant_indices
        # A stock library is small and contains useful exact paths. Keep a
        # complete small page even under pressure; shrink actor pages instead.
        page_limit = max(limit, 12) if key == 'assets' else limit
        previous = value[-1] if value and isinstance(value[-1], dict) and value[-1].get('truncated') is True and 'omitted_items' in value[-1] else {}
        records = value[:-1] if previous else value
        indices = relevant_indices(records, targets, page_limit)
        selected = [records[i] for i in indices]
        result = [compact_observations(item, depth + 1, limit, key, targets) for item in selected]
        omitted = previous.get('omitted_items', 0) + len(records) - len(selected)
        if omitted:
            from ..diagnostics.observability import IDENTIFIERS
            identities = [{k: v for k, v in item.items() if k in IDENTIFIERS} for item in selected if isinstance(item, dict)]
            source_indices = previous.get('selected_indices', list(range(len(records))))
            marker = {"truncated": True, "omitted_items": omitted,
                      "identities": identities, 'selected_indices': [source_indices[i] for i in indices],
                      "next": "Use archive recall by event/field/offset or a focused native query"}
            overview = previous.get('landscape_overview') or (landscape_overview(records) if key == 'actors' else None)
            if overview:
                marker['landscape_overview'] = copy.deepcopy(overview)
                # Exact identities are already retained in each selected row.
                # Repeating long generated terrain paths wastes context space.
                marker.pop('identities')
            result.append(marker)
        return result
    if isinstance(value, dict):
        return {name: compact_observations(item, depth + 1, limit, name, targets) for name, item in value.items()}
    from ..diagnostics.observability import IDENTIFIERS
    if isinstance(value, str) and len(value) > 800 and key not in IDENTIFIERS:
        return value[:800] + " [truncated; inspect target again]"
    return value


def runtime_interfaces(context, *, selected=None):
    """Expose registered authoring contracts even before the first asset exists."""
    data = context.get('capabilities') or {}
    available = {m['name'] for m in context.get('action_catalog', [])}
    interfaces = {}
    if selected and 'blueprint.widget.edit' in available and any(name.startswith('blueprint.widget.') for name in selected):
        interfaces['umg'] = prompt("runtime_interfaces", "umg")
        if data.get('widget_component'):
            interfaces['umg'] += prompt("runtime_interfaces", "widget-component", component=data['widget_component'])
    if selected and 'blueprint.state.configure' in available and any(name.startswith('blueprint.state.') for name in selected):
        interfaces['states'] = prompt("runtime_interfaces", "states")
    if context.get('phase') == 'action' and 'blueprint.graph.add_event_input' in available:
        interfaces['event_parameters'] = prompt("runtime_interfaces", "event-parameters")
        if 'blueprint.graph.refresh_node' in available:
            interfaces['event_parameters'] += prompt("runtime_interfaces", "refresh-call-pins")
    edit = next((meta for meta in context.get('action_catalog', []) if meta['name'] == 'blueprint.edit'), {})
    operations = edit.get('arguments_schema', {}).get('properties', {}).get('operations', {}).get('items', {})
    if (selected is None or 'blueprint.edit' in selected) and any(
           'array' in v['properties'].get('container', {}).get('enum', [])
           and v['properties']['operation']['const'] == 'add_variable' for v in operations.get('anyOf', [])):
        interfaces['blueprint_variables'] = prompt("runtime_interfaces", "blueprint-variables")
    if context.get('phase') == 'action' and any(
            v['properties']['operation']['const'] == 'set_collision_profile' for v in operations.get('anyOf', [])):
        interfaces['collision_presets'] = prompt("runtime_interfaces", "collision-presets")
    if 'object.call' in available and data.get('object_call_contracts'):
        interfaces['object_call_contracts'] = data['object_call_contracts']
    if 'graph.describe_node' in available and data.get('graph_bridge_available'):
        from .contracts.action_contract import NODE_SCHEMAS
        kinds = (data.get('graph_bridge') or {}).get('node_kinds', [])
        interfaces['graph_node_parameters'] = {
            kind: [key for key in NODE_SCHEMAS[kind]['required'] if key != 'kind']
            for kind in kinds if kind in NODE_SCHEMAS}
        if 'enhanced_input_action' in kinds:
            interfaces['input_event'] = prompt("runtime_interfaces", "input-event")
    if 'blueprint.edit' in available and data.get('scoped_input_component'):
        interfaces['local_input'] = {
            'component_type': data['scoped_input_component'],
            'owner': 'Pawn', 'properties': {'mapping_context': {'$type': 'object', 'path': '/Game/...'},
                                            'priority': 'integer'},
            'lifecycle': prompt("runtime_interfaces", "local-input")}
    return interfaces


def compact_catalog(catalog):
    return [{key: (value[:120] if key == "description" else value)
             for key, value in meta.items() if key in {"name", "description", "arguments_schema"}}
            for meta in catalog]


def recent_observations(history, limit=4, targets=()):
    if not isinstance(history, list):
        return compact_observations(history, limit=limit, targets=targets)
    # Keep the latest response for every distinct query, not just the last N
    # history envelopes. Help/preflight/repeated level reads must not evict an
    # asset search needed for the next edit. These are evidence snapshots, not
    # a read cache: every requested native command still executes normally.
    snapshots = {}
    epoch = 0
    entries = []
    for entry in history:
        if isinstance(entry, dict) and entry.get('phase') == 'acceptance' and entry.get('probes'):
            entries.extend({'phase': 'acceptance', 'document': {'commands': [probe]}, 'result': response}
                           for probe, response in zip(entry['probes'], entry.get('results', [])))
        else:
            entries.append(entry)
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if entry.get('evidence_snapshot'):
            snapshots[signature([entry['action'], entry.get('arguments', {})])] = copy.deepcopy(entry)
            epoch = max(epoch, entry.get('mutation_epoch', 0), entry.get('current_mutation_epoch', 0))
            continue
        phase = entry.get('phase', '')
        if 'preflight' in phase or phase in {'tool_help', 'memory', 'recovery'}:
            continue
        document = entry.get('document', {})
        commands = document.get('commands', [])
        result = entry.get('result', {})
        if not isinstance(result, dict) or document.get('dry_run'):
            continue
        if any(is_mutating(c) for c in commands if isinstance(c, dict) and c.get('action') in ACTION_METADATA):
            epoch += 1
        returned = {c.get('id'): c for c in result.get('commands', []) if isinstance(c, dict)}
        for command in commands:
            if not isinstance(command, dict) or command.get('action') not in ACTION_METADATA:
                continue
            answer = returned.get(command.get('id'))
            if not answer or command['action'].startswith('system.'):
                continue
            snapshot = {'evidence_snapshot': True, 'phase': phase, 'mutation_epoch': epoch,
                        'action': command['action'], 'arguments': copy.deepcopy(command.get('arguments', {})),
                        'result': {k: copy.deepcopy(answer[k]) for k in ('success', 'data', 'error', 'error_code', 'changed_objects') if k in answer}}
            snapshot['result'].setdefault('changed_objects', copy.deepcopy(result.get('changed_objects', [])))
            query = command_key(snapshot)
            snapshots.pop(query, None)
            snapshots[query] = snapshot
    if snapshots:
        # Retain one observation per query. The context manager evicts by
        # relevance and freshness only when the actual request exceeds budget.
        selected = list(snapshots.values())
        projected = compact_observations(selected, limit=limit, targets=targets, key='commands')
        # Compaction never changes query arguments; they bind data to the read.
        for source, row in zip(selected, projected):
            row['arguments'] = source['arguments']
            row['current_mutation_epoch'] = epoch
        return projected
    tail = history[-limit:]
    result = [compact_observations(item, limit=limit, targets=targets) for item in tail]
    if len(history) > limit:
        result.insert(0, {"truncated": True, "omitted_history_entries": len(history) - limit})
    return result


def _service_retry_delay(headers, attempt):
    value = (headers or {}).get("Retry-After")
    if value:
        try:
            if value.strip().isdigit():
                return int(value)
            return max(0, math.ceil(parsedate_to_datetime(value).timestamp() - time.time()))
        except (ValueError, OverflowError, OSError):
            pass
    return 2 ** (attempt + 1)


def _generic_invalid_request(detail):
    """Some gateways omit the offending field when rejecting a union schema."""
    try:
        body = json.loads(detail)
    except ValueError:
        return False
    error = body.get("error") if isinstance(body, dict) else None
    return (isinstance(error, dict) and error.get("type") == "invalid_request_error"
            and error.get("code") == "invalid_request" and not error.get("param")
            and "please check the request parameters" in str(error.get("message", "")).lower())


def wire_schema(value):
    """Local grammar decoders require fully anchored regexes for prefix rules."""
    if isinstance(value, list):
        return [wire_schema(item) for item in value]
    if isinstance(value, dict):
        result = {key: wire_schema(item) for key, item in value.items()}
        pattern = result.get("pattern")
        # Avoid zero-length repetition conversion altogether. LM Studio/Bonsai
        # was tested with const:[]; this compiles as a literal empty array and
        # preserves the exact invariant instead of allowing payload commands.
        if result.get("type") == "array" and result.get("maxItems") == 0:
            for key in ('maxItems', 'minItems', 'items'):
                result.pop(key, None)
            result['const'] = []
        if isinstance(pattern, str):
            if "(?" in pattern:
                # Decoder grammar supports only a regex subset. The original
                # pattern is still enforced by the host contract validator.
                result.pop("pattern")
            elif pattern.startswith("^") and not pattern.endswith("$"):
                result["pattern"] = pattern + ".*$"
        # Some local converters cannot combine an object shell with untyped
        # required/properties alternatives. Distribute the common object schema
        # over the alternatives; JSON Schema semantics remain unchanged.
        for choice in ('oneOf', 'anyOf'):
            branches = result.get(choice)
            if result.get('type') == 'object' and isinstance(branches, list) and branches and all(
                    isinstance(branch, dict) and set(branch) <= {'required', 'properties'} and
                    set(branch.get('properties', {})) <= set(result.get('properties', {})) and
                    all(isinstance(constraints, dict) and isinstance(result['properties'][name], dict) and
                            all(key not in result['properties'][name] or result['properties'][name][key] == value
                            for key, value in constraints.items()) for name, constraints in branch.get('properties', {}).items())
                    for branch in branches):
                shell = {k: v for k, v in result.items() if k != choice}
                expanded = []
                exclusive_keys = {branch['required'][0] for branch in branches} if choice == 'oneOf' and all(
                    len(branch.get('required', [])) == 1 and not branch.get('properties') for branch in branches) else set()
                for branch in branches:
                    item = copy.deepcopy(shell)
                    for name, constraints in branch.get('properties', {}).items():
                        item['properties'][name] = {**item['properties'][name], **constraints}
                    item['required'] = list(dict.fromkeys(item.get('required', []) + branch.get('required', [])))
                    for key in exclusive_keys - set(branch.get('required', [])):
                        item['properties'].pop(key, None)
                    expanded.append(item)
                return {choice: expanded}
        return result
    return value


class OpenAICompatiblePlanner(OpenAITransport):
    supports_requirement_migration = True
    MAX_CORRECTIONS = 2
    CAPABILITY_CACHE = {}
    FORMAT_REJECTION_CACHE = {}
    DIALECT_REJECTION_CACHE = {}

    def _dialect_identity(self):
        import hashlib
        return (self.endpoint, self.model, self.profile['api_style'], self.profile.get('oauth_account'),
                hashlib.sha256(self.api_key.encode()).hexdigest())

    def _profile_identity(self):
        return (*self._dialect_identity(), json.dumps(self.profile, sort_keys=True))

    def _restore_format_rejections(self, identity):
        self._format_rejections.clear()
        cached = self.FORMAT_REJECTION_CACHE.get(identity)
        if cached and time.monotonic() - cached['at'] < 3600:
            self._format_rejections.update(cached['rejections'])
        dialect = self.DIALECT_REJECTION_CACHE.get(self._dialect_identity())
        if dialect and time.monotonic() - dialect['at'] < 3600:
            self._format_rejections.update(dialect['rejections'])
        self._capability_identity = identity
    def __init__(self, endpoint: Optional[str] = None, model: Optional[str] = None, api_key: Optional[str] = None, timeout: float = 240.0, max_corrections: int = MAX_CORRECTIONS, profile=None) -> None:
        account = (profile or {}).get('oauth_account') if isinstance(profile, dict) else None
        if account and api_key:
            raise ProviderError('Choose either an OAuth account or an API key')
        self.endpoint, headers = connection_settings(endpoint, '' if account else api_key)
        self._previous_call = None
        self._server_window = None
        self.model = model or os.environ.get("UNREAL_HARNESS_LLM_MODEL")
        self.api_key = headers.get("Authorization", "")[7:]
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Model timeout must be finite and positive")
        self.profile = validate_profile(profile)
        from ..providers.routing import Ledger
        self.ledger = Ledger()
        self.timeout = self.profile['timeout'] if profile and 'timeout' in profile else timeout
        self.max_corrections = self.profile['max_corrections'] if profile and 'max_corrections' in profile else max(0, min(int(max_corrections), 2))
        self.server_capabilities = {'json_schema': 'untested', 'json_object': 'untested', 'reasoning_fields': 'untested'}
        self._format_rejections = set()
        self._ambiguous_fallbacks = {}
        self._routing_cache = {}
        self.metrics = {'requests': 0, 'input_characters': 0, 'estimated_input_tokens': 0, 'output_characters': 0, 'usage': [], 'fallbacks': 0}
        if not self.model:
            raise ProviderError("LLM model is required (--model or UNREAL_HARNESS_LLM_MODEL)")

    def __call__(self, task: str, context: Dict[str, Any]) -> Dict[str, Any]:
        capabilities = context.get("capabilities", {})
        raw_actions = capabilities.get("actions", []) if isinstance(capabilities, dict) else []
        catalog = [a if isinstance(a, str) else a.get("name", a.get("action", "")) for a in raw_actions if isinstance(a, (str, dict))]
        catalog = [a for a in catalog if a]
        schemas = context["action_catalog"] if "action_catalog" in context else describe_contract(catalog or None)
        if context.get("read_only"):
            schemas = read_catalog(schemas)
            catalog = [meta["name"] for meta in schemas]
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        if len(json.dumps(schemas)) > 12000:
            selected = self._select_actions(task, schemas, headers)
            if getattr(selected, 'missing_capability', None):
                raise ProviderError(AUTHORING_GAPS[selected.missing_capability])
            cap = self.profile['catalog_size'] if self.profile['catalog_mode'] == 'fixed' else None
            schemas = resolve_selection(schemas, selected, task=task, read_only=context.get('read_only', False),
                                        limit=catalog_limit(schemas, self.profile, context, explicit_limit=cap))
            schemas = select_catalog(schemas, [], self.profile, context, explicit_limit=cap)
        if not schemas:
            raise ProviderError("Task is unsupported by the available action catalog")
        catalog = [meta["name"] for meta in schemas]
        argument_schemas = {meta['name']: meta['arguments_schema'] for meta in schemas}
        system = (
            prompt("single_pass", "system")
        )
        system += prompt("single_pass", "clarify")
        if context.get("verification_only"):
            system += prompt("single_pass", "verification")
        user = json.dumps({"task": task, "capabilities": capabilities,
                           "action_catalog": schemas, "allowed_actions": catalog,
                           "verification_context": {key: context[key] for key in ("plan", "execution_result") if key in context}}, ensure_ascii=False)
        payload = {"model": self.model, "temperature": 0,
                   "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
                   "response_format": {"type": "json_object"}}
        messages = list(payload["messages"])
        output_schema = {'type': 'object', 'properties': {'format_version': {'enum': ['1.0']},
                         'commands': {'type': 'array', 'items': command_schema(set(catalog), schemas), 'maxItems': 200}},
                         'required': ['commands'], 'additionalProperties': False}
        if context.get('verification_only'):
            output_schema['properties']['assertions'] = {'type': 'array', 'items': {'type': 'object'}}
        for attempt in range(self.max_corrections + 1):
            plan = None
            current = dict(payload, messages=list(messages))
            body = self._request_safe(current, headers, catalog, output_schema)
            try:
                plan = self._parse_plan(body)
                if isinstance(plan, dict) and "clarification" in plan:
                    clarification = plan["clarification"]
                    if (not isinstance(clarification, dict) or not isinstance(clarification.get("question"), str) or
                            not clarification["question"].strip() or not isinstance(clarification.get("options", []), list) or
                            any(not isinstance(option, str) for option in clarification.get("options", []))):
                        raise ProviderError("LLM clarification is malformed")
                    return {"clarification": clarification}
                document = {key: value for key, value in plan.items() if key != "assertions"} if context.get("verification_only") else plan
                if context.get("verification_only") and any(is_mutating(c) for c in document.get("commands", [])):
                    raise ProviderError("Read-only plans cannot mutate or save")
                validate_document(document, planner=True)
                self.validate_plan(document, catalog)
                for command in document['commands']:
                    action = command['action']
                    check(command.get('arguments', {}), argument_schemas[action], action)
                return plan
            except (ActionValidationError, ProviderError) as exc:
                if getattr(exc, 'category', None) in {'refusal', 'http_api', 'permissions', 'timeout'}:
                    raise
                if attempt >= self.max_corrections:
                    raise ProviderError("LLM plan rejected after {} correction attempts: {}".format(self.max_corrections, exc)) from exc
                attempted_commands = plan.get('commands') if isinstance(plan, dict) else None
                attempted = [c.get('action') for c in attempted_commands if isinstance(c, dict)] if isinstance(attempted_commands, list) else []
                messages = messages[:2] + [{"role": "user", "content": json.dumps({
                    "original_task": task, "validation_error": str(exc),
                    "instruction": prompt("single_pass", "repair"),
                    "action_schemas": [meta for meta in schemas if meta['name'] in attempted] or schemas,
                }, ensure_ascii=False)}]
        raise ProviderError("LLM plan rejected")

    def _authoring_gap(self, task):
        schema = {"type": "object", "properties": {
            "outcome": {"type": "string", "enum": ["factory_or_other", *AUTHORING_GAPS]}},
            "required": ["outcome"], "additionalProperties": False}
        answer = self._structured(
            prompt("authoring_gate", "system"),
            {"task": task, "stage": "authoring_gate"}, schema,
            lambda response: check(response, schema, "authoring_gate", allow_refs=False))
        return answer['outcome'] if answer['outcome'] in AUTHORING_GAPS else None

    def _select_actions(self, task, schemas, headers, *, previous_task=None):
        import re
        # These hints select a cheap classification request, not a refusal.
        # The decision still distinguishes asset creation/placement from authoring.
        early_gate = bool(re.search(r'mesh|geometr|skelet|animat|меш|геометр|скелет|анимац', task, re.I)
                          and re.search(r'generat|synthesi|from scratch|с нуля|сгенерир|синтез', task, re.I))
        if early_gate:
            missing = self._authoring_gap(task)
            if missing:
                return ActionSelection([], missing)
        names = list(dict.fromkeys(m["name"] for m in schemas))
        if not names:
            return ActionSelection([])
        selection_schema = {"type": "object", "properties": {
            "outcome": {"type": "string", "enum": ["editor_result", "playable"]},
            "spatial": {"type": "boolean"},
            "actions": {"type": "array", "items": {"type": "string", "enum": names}, "minItems": 0, "maxItems": len(names)}},
            "required": ["outcome", "spatial", "actions"], "additionalProperties": False}
        instruction = (
             prompt("capability_routing", "system"))
        def validate_selection(selection):
            # Routing is a set. Only execution batches have command-count limits.
            if isinstance(selection, dict):
                selection.setdefault('spatial', False)
                actions = selection.get('actions')
                if isinstance(actions, list) and all(isinstance(a, str) for a in actions):
                    selection['actions'] = list(dict.fromkeys(actions))
            check(selection, selection_schema, "action_selection", allow_refs=False)
        selection = self._structured(instruction, {
            "stage": "routing", "task": task, "previous_task": previous_task,
            "workflow_skills": workflow_guidance(schemas),
            "catalog": [{key: m[key] for key in ("name", "description", "mutates", "workflow", "discovery")
                         if key in m} for m in schemas],
        }, selection_schema, validate_selection)
        missing = None
        if not early_gate and 'asset.create' in selection['actions']:
            # Factories also accept some mesh/animation *asset classes*. Check
            # the requested output separately before spending time discovering
            # factories that cannot produce its contents.
            missing = self._authoring_gap(task)
        return ActionSelection([] if missing else selection["actions"], missing,
                               playable=selection["outcome"] == "playable", spatial=selection.get('spatial', False))

    def prepare_spatial_plan(self, task, context):
        from .scene.program import plan_scene
        return plan_scene(self, task, context)

    def review_spatial_plan(self, task, context):
        from .scene.program import review_scene
        return review_scene(self, task, context)

    def prepare_bounded_plan(self, task, context):
        import re
        from .scene.plan import SCENE_WRITES, scene_criteria, observed_mesh_paths, observed_actor_labels
        from .blueprint.plan import BLUEPRINT_WRITES, COMPONENT_OPS, blueprint_criteria, named_components
        scope = getattr(self, '_resolved_capability_scope', None)
        if (not scope or scope['task'] != task or context.get('read_only') or getattr(self, '_fast_recipe', None)
                or 'gameplay.verify_startup' in scope['actions']):
            return None
        catalog = context['action_catalog']
        if scope['catalog'] != signature([m['name'] for m in catalog]):
            return None
        writes = [m for m in catalog if m['mutates'] and m['name'] in scope['actions']]
        from ..verification.requirements import requests_save
        save_requested = requests_save(task, read_only=context.get('read_only'))
        core_writes = [m for m in writes if m['name'] not in {'project.save', 'asset.save'}]
        names = {m['name'] for m in (writes if save_requested else core_writes)}
        if not names:
            return None
        available = {m['name'] for m in catalog}
        revision = context.get('plan_revision')
        history = context.get('history', [])
        extra_context = {}
        is_scene_only = (
            'level.inspect' in available
            and not save_requested
            and (names <= SCENE_WRITES
                 or (bool(names & SCENE_WRITES)
                     and not re.search(r'\b(blueprint|блюпринт|character|персонаж|material|материал|folder|папк|каталог|property|свойств|/Game/|/Script/)\b', task, re.I)))
        )
        if is_scene_only:
            stage = 'scene_plan'
            def compiler(goal, commands, scene_kind=None):
                return scene_criteria(goal, commands, history=history, scene_kind=scene_kind)
            meshes = sorted(observed_mesh_paths(history))[:24]
            target = actor_target(task)
            if target:
                extra_context["required_actor_fields"] = target
            existing_labels = sorted(observed_actor_labels(history))[-40:]
            if existing_labels:
                extra_context['existing_actor_labels'] = existing_labels
            if not revision:
                writes = [m for m in core_writes if m['name'] in SCENE_WRITES]
            if revision:
                writes = [m for m in catalog if m['name'] in SCENE_WRITES]
            writes = copy.deepcopy([m for m in writes if m['name'] != 'level.spawn_actor' or meshes])
            if not writes:
                return None
            pbr_requested = bool(re.search(r'metallic|roughness|металл\w*|шероховат\w*', task, re.I))
            for meta in writes:
                if meta['name'] == 'level.create_primitive' and not pbr_requested:
                    meta['arguments_schema']['properties'].pop('metallic', None)
                    meta['arguments_schema']['properties'].pop('roughness', None)
                if meta['name'] == 'level.spawn_actor':
                    args = meta['arguments_schema']
                    args.pop('oneOf', None)
                    args['properties'].pop('class', None)
                    args['properties'].pop('level', None)
                    args['properties']['asset'] = dict(args['properties']['asset'], enum=meshes)
                    args['required'] = ['asset', 'actor_label']
                    if target.get("static_mesh") in meshes:
                        args["properties"]["asset"] = {"const": target["static_mesh"]}
                    if target.get("tags"):
                        args["properties"]["tags"] = {"const": target["tags"]}
                        args["required"].append("tags")
                    if target.get("static_mesh") in meshes and target.get("label") and target["label"] not in existing_labels:
                        args["properties"]["actor_label"] = {"const": target["label"]}
                        transform = {key: target[key] for key in ("location", "rotation", "scale") if key in target}
                        if transform:
                            args["properties"]["transform"] = obj(
                                {key: {"const": value} for key, value in transform.items()}, list(transform))
                            args["required"].append("transform")
            operation_guide = (
                prompt("bounded_plan", "scene")
            )



        elif (core_writes and 'blueprint.create' in {m['name'] for m in core_writes}
                and {'blueprint.inspect', 'asset.inspect'} <= available
                and ({m['name'] for m in core_writes} <= BLUEPRINT_WRITES
                     or not re.search(r'\b(EventGraph|BeginPlay|EventTick|Branch|Sequence|AddMovementInput|PrintString|CustomEvent|blueprint\.graph|узел|нод\w*|пин\w*|событи\w*)\b', task, re.I))):
            from .recipes import literal_paths, explicit_requirements
            stage, compiler = 'blueprint_plan', blueprint_criteria
            operation_guide = (prompt("bounded_plan", "blueprint"))
            writes = copy.deepcopy([m for m in core_writes if m['name'] in BLUEPRINT_WRITES])
            paths = literal_paths(task)
            folders = sorted(p for p in paths if p.startswith('/Game/'))
            if len(folders) > 1:
                return None
            folder = folders[0] if folders else '/Game/HarnessGenerated'
            without_paths = task
            for path in paths:
                without_paths = without_paths.replace(path, ' ')
            identifiers = explicit_requirements(without_paths)
            if len(identifiers) > 1:
                return None
            is_character = bool(re.search(r'character|персонаж', task, re.I))
            name = identifiers[0] if identifiers else ('BP_Character' if is_character else None)
            if not name:
                return None
            if not identifiers and is_character:
                observed_text = json.dumps(history, ensure_ascii=False)
                candidate = name
                suffix = 2
                while f'{folder}/{candidate}' in observed_text or f'"{candidate}"' in observed_text:
                    candidate = f'{name}_{suffix}'
                    suffix += 1
                name = candidate
            package = folder + '/' + name
            explicit_components = {p for p in paths if p.startswith('/Script/') and p.endswith('Component')}
            default_components = {'/Script/Engine.SceneComponent', '/Script/Engine.StaticMeshComponent'}
            if is_character:
                default_components |= {'/Script/Engine.SkeletalMeshComponent', '/Script/Engine.CapsuleComponent'}
            component_classes = sorted(explicit_components or default_components)
            import re
            mentioned = [p for p in component_classes if re.search(r'(?<!\w)' + re.escape(p.rsplit('.', 1)[-1]) + r'(?!\w)', without_paths, re.I)]
            component_classes = mentioned or component_classes
            requested = named_components(task)
            parent_classes = sorted(p for p in paths if p.startswith('/Script/') and p not in explicit_components)
            if not parent_classes and is_character:
                parent_classes = ['/Script/Engine.Character']
            if is_character and not mentioned and not explicit_components:
                writes = [m for m in writes if m['name'] == 'blueprint.create']
                operation_guide = (prompt("bounded_plan", "character"))
            for meta in writes:
                props = meta['arguments_schema']['properties']
                if meta['name'] == 'blueprint.create':
                    props['folder'] = dict(props['folder'], const=folder)
                    props['name'] = dict(props['name'], const=name)
                    if parent_classes:
                        props['parent_class'] = dict(props['parent_class'], enum=parent_classes)
                elif 'blueprint' in props:
                    props['blueprint'] = dict(props['blueprint'], enum=[package, package + '.' + name])
                if meta['name'] == 'blueprint.edit':
                    ops = props['operations']
                    ops['items']['anyOf'] = [variant for variant in ops['items']['anyOf']
                                            if variant['properties']['operation']['const'] in COMPONENT_OPS]
                    for variant in ops['items']['anyOf']:
                        variant_props = variant['properties']
                        if len(requested) == 1 and 'component_name' in variant_props:
                            variant_props['component_name'] = {'const': requested[0][1]}
                        if 'component_type' in variant_props:
                            variant_props['component_type'] = dict(variant_props['component_type'], enum=component_classes)
                    ops['maxItems'] = 8
        else:
            return None
        wire_items = probe_command_schema(writes)
        for variant in wire_items['oneOf']:
            if 'id' in variant.get('required', []):
                variant['required'].remove('id')
        schema_props = {
            "commands": {"type": "array", "items": wire_items,
                         "maxItems": self.profile['max_mutations']}
        }
        schema_req = ["commands"]
        if stage == 'scene_plan':
            schema_props["scene_kind"] = {"type": "string", "enum": ["single_or_layout", "composite_assembly"]}
            schema_req = ["scene_kind", "commands"]
        schema = {"type": "object", "properties": schema_props,
                  "required": schema_req, "additionalProperties": False}

        def validate(plan):
            if isinstance(plan, dict) and isinstance(plan.get('commands'), list):
                self._assign_ids(plan['commands'])
            check(plan, schema, stage, allow_refs=False)
            self._last_scene_kind = plan.get('scene_kind') if isinstance(plan, dict) else None
            if plan['commands']:
                if stage == 'scene_plan':
                    compiler(task, plan['commands'], scene_kind=self._last_scene_kind)
                else:
                    compiler(task, plan['commands'])

        empty_plan = '{"scene_kind":"single_or_layout","commands":[]}' if stage == 'scene_plan' else '{"commands":[]}'
        plan = self._structured(
            prompt("bounded_plan", "before-empty-plan") + empty_plan + prompt("bounded_plan", "after-empty-plan")
            + operation_guide,
            {'task': task, 'stage': stage, 'catalog': compact_catalog(writes),
             'previous_task': summarize_previous_task(context.get('previous_task')),
             'plan_revision': revision, 'observations': history, **extra_context}, schema, validate)
        return plan['commands'] or None

    def review_bounded_plan(self, task, commands, context):
        from .scene.plan import SCENE_WRITES, scene_criteria
        primitive_cmds = [c for c in commands if c.get('action') == 'level.create_primitive']
        primitives = len(primitive_cmds)
        scene_kind = getattr(self, '_last_scene_kind', None)
        if commands and all(c.get('action') in SCENE_WRITES for c in commands):
            inferred_kind = scene_kind or ('composite_assembly' if primitives >= 5 else None)
            try:
                scene_criteria(task, commands, history=context.get('history', ()), scene_kind=inferred_kind)
            except ValueError as exc:
                return {'verdict': 'incomplete', 'reason': str(exc)}
            if primitives == len(commands) and inferred_kind == 'single_or_layout':
                from ..verification.goal_checks import scene_requirement
                if not scene_requirement(task) and not context.get('relationships'):
                    return {'verdict': 'matches', 'reason': 'Native primitive checks compiled for readback'}
        schema = {"type": "object", "properties": {
            "reason": {"type": "string", "minLength": 1, "maxLength": 240},
            "verdict": {"type": "string", "enum": ["matches", "incomplete", "uncertain"]}},
            "required": ["reason", "verdict"], "additionalProperties": False}
        probes = [m for m in context.get('action_catalog', []) if not m['mutates']
                  and m['name'] in {'asset.search', 'level.inspect', 'blueprint.inspect'}]
        if probes and not context.get('plan_revision'):
            rejection = copy.deepcopy(schema)
            rejection['properties']['verdict']['enum'] = ['incomplete', 'uncertain']
            rejection['properties']['inspection'] = probe_command_schema(probes)
            schema['properties']['verdict']['enum'] = ['matches']
            schema = {'oneOf': [schema, rejection]}
        return self._structured(
            prompt("plan_review", "system"),
            {'task': task, 'stage': 'plan_review', 'proposed_commands': commands,
             'previous_task': summarize_previous_task(context.get('previous_task')),
             'observations': context.get('history', [])}, schema,
            lambda reply: check(reply, schema, 'plan_review', allow_refs=False))

    def supports_vision(self):
        if self.profile.get('image_input') is not None:
            return self.profile['image_input']
        if hasattr(self, '_vision_supported'):
            return self._vision_supported
        if not self.profile.get('probe_schema', True):
            self._vision_supported = False
            return False
        info = self.server_capabilities.get('model_info')
        if info is None:
            try:
                info = model_info(endpoint=self.endpoint, model=self.model, api_key=self.api_key, timeout=2.0)
                self.server_capabilities['model_info'] = info
            except Exception:
                info = {}
        self._vision_supported = bool((info.get('capabilities') or {}).get('vision'))
        return self._vision_supported

    def review_viewport_capture(self, task, viewport_capture, commands):
        import base64
        import re
        from pathlib import Path
        from .visual.evidence import image_sharing_allowed, requires_visual_review
        request = (getattr(self, 'prompt_context', None) or {}).get('original_request', task)
        if not image_sharing_allowed(request, self.endpoint, self.profile):
            return None
        if not commands and not requires_visual_review(task):
            return None
        if not isinstance(viewport_capture, dict):
            return None
        image_path = viewport_capture.get('image_path')
        if not isinstance(image_path, str) or not image_path or not Path(image_path).is_absolute():
            return None
        # The runtime exports only PNGs under <project>/Saved/HarnessAudit.
        # Resolve links before checking: an arbitrary local file is never an image input.
        try:
            path = Path(image_path).resolve(strict=True)
        except (OSError, ValueError, RuntimeError):
            return None
        if (not path.is_file() or path.parent.name != 'HarnessAudit' or path.parent.parent.name != 'Saved'
                or not re.fullmatch(r'viewport_[A-Za-z0-9_-]+\.png', path.name)):
            return None
        primitive_cmds = [c for c in commands if isinstance(c, dict) and c.get('action', '').startswith('level.')]
        try:
            with path.open('rb') as handle:
                raw_bytes = handle.read(512 * 1024 + 1)
            if not raw_bytes.startswith(b'\x89PNG\r\n\x1a\n') or len(raw_bytes) > 512 * 1024:
                return None
            b64 = base64.b64encode(raw_bytes).decode('ascii')
        except OSError:
            return None
        if not self.supports_vision():
            return None
        schema = {
            "type": "object",
            "properties": {
                "verdict": {"type": "string", "enum": ["matches", "needs_adjustment", "uncertain"]},
                "reason": {"type": "string", "minLength": 1, "maxLength": 160},
            },
            "required": ["verdict", "reason"],
            "additionalProperties": False,
        }
        summary = [
            {
                "label": c["arguments"].get("actor_label"),
                "shape": c["arguments"].get("shape"),
                "color": c["arguments"].get("color"),
                "transform": c["arguments"].get("transform", {}),
            }
            for c in primitive_cmds
        ]
        _, headers = connection_settings(self.endpoint, self.api_key)
        payload = {
            "model": self.model,
            "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {
                    "role": "system",
                    "content": (
                        prompt("viewport_review", "system")
                    ),
                },
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": json.dumps({"task": task, "parts": summary}, ensure_ascii=False)},
                        {"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}},
                    ],
                },
            ],
        }
        try:
            body = self._request_safe(payload, headers, output_schema=schema)
            parsed = self._parse_plan(body)
            check(parsed, schema, "viewport_vlm_review", allow_refs=False)
            return parsed
        except Exception:
            return None

    def prepare_play_check(self, task, context):
        history = context.get("history", [])
        world = next((command.get("data") for entry in reversed(history)
                      for command in entry.get("result", {}).get("commands", [])
                      if command.get("success") and not command.get("skipped")
                      and command.get("action") == "gameplay.inspect_level"), None)
        if not world or not all(world.get(key) for key in ("world", "game_mode", "default_pawn")):
            return None
        from .recipes import explicit_requirements, literal_paths, observed_play_actors, play_actor_names
        if any(path.startswith("/Script/") and path not in {world["game_mode"], world["default_pawn"]}
               for path in literal_paths(task)):
            return None
        names = {meta["name"] for meta in context["action_catalog"]}
        if "gameplay.verify_startup" not in names:
            return None
        requirements = set(explicit_requirements(task))
        actor_targets = []
        for path, actor in observed_play_actors(history).items():
            matched = sorted(requirements & (play_actor_names(actor) | {path}))
            if matched:
                actor_targets.append({"requested_names": matched, "target": {"actor_path": path},
                                      "location": actor.get("location")})
        reads = sorted(names & {"level.inspect", "object.describe", "object.inspect", "asset.search", "blueprint.inspect"})
        inspection = copy.deepcopy(PREPARATION_SCHEMA["properties"]["inspection"])
        inspection["items"]["properties"]["action"] = {"enum": reads}
        # Restrict explicit boolean properties to equality checks. A numeric
        # delta cannot establish a boolean value, even when it happens to be 1.
        import re
        boolean_checks = {name.casefold(): expected.casefold() == "true"
                          for name, expected in re.findall(
                              r'\b(?:property|свойств\w*)\s+["\x27]?([A-Za-z_]\w*)["\x27]?[^.!?\n]{0,60}?\b(true|false)\b',
                              task, re.I)}
        play_contract = next(meta for meta in context['action_catalog'] if meta['name'] == 'gameplay.verify_startup')
        steps_contract = play_contract['arguments_schema']['properties']['steps']
        step_schema = copy.deepcopy(steps_contract['items'])
        if boolean_checks and not re.search(r'delta|изменени\w*|разниц\w*|увелич\w*|decreas\w*|increas\w*', task, re.I):
            step_schema['anyOf'] = [variant for variant in step_schema['anyOf']
                                    if variant['properties']['kind']['const'] not in {'capture_property', 'assert_property_delta'}]
        variants = [
            obj({"status": {"const": "ready"}, "steps": arr(step_schema, 0, steps_contract.get('maxItems', 8))}, ["status", "steps"]),
            obj({"status": {"const": "unsupported"}, "reason": {"type": "string"}}, ["status", "reason"]),
        ]
        if reads:
            variants.append(obj({"status": {"const": "inspect"}, "inspection": inspection}, ["status", "inspection"]))
        schema = {"oneOf": variants}

        def preparation(answer):
            status = answer["status"]
            result = {"status": status, "goal": task, "criteria": []}
            if status != "ready":
                result.update(answer)
                return result
            arguments = {"world": world["world"], "game_mode": world["game_mode"], "pawn": world["default_pawn"]}
            if answer["steps"]:
                arguments["steps"] = answer["steps"]
            result["criteria"] = [play_criterion(arguments)]
            return result

        def validate(answer):
            if isinstance(answer, dict) and isinstance(answer.get("inspection"), list):
                self._assign_ids([command for command in answer["inspection"] if isinstance(command, dict)])
            check(answer, schema, "play preparation", allow_refs=False)
            prepared = preparation(answer)
            validate_preparation(prepared)
            if answer["status"] == "inspect":
                validate_document({"commands": answer["inspection"]})
            if answer["status"] == "ready":
                for step in answer["steps"]:
                    target = step.get('target')
                    if isinstance(target, dict) and target.get('tag') in {world['game_mode'], world['default_pawn']}:
                        raise ValueError("Class paths are not tags. Use literal target 'pawn' or 'game_mode'.")
                for name, expected in boolean_checks.items():
                    if not any(step['kind'] == 'assert_property' and step['property'].casefold() == name
                               and step['equals'] is expected for step in answer['steps']):
                        raise ValueError("Expected assert_property on " + name + " with equals=" + json.dumps(expected))
                issues = criteria_errors(prepared["criteria"], names, task, history)
                if issues:
                    raise CriteriaResponseError(issues)

        answer = self._structured(
            prompt("play_verification", "system"),
            {"task": task, "world": world, "actor_targets": actor_targets, "inspection_tools": reads, "observations": history,
             "session_state": context.get("session_state"), "stage": "play_criteria"}, schema, validate)
        if answer["status"] == "ready" and not answer["steps"]:
            return None
        return preparation(answer)

    def review_strategy(self, task, context):
        """Advisory only. Never return an executable command or change authorizations."""
        options = context['options']
        schema = obj({'decision': {'enum': options},
                      'reason': {'type': 'string', 'minLength': 1, 'maxLength': 600},
                      'approach': {'type': 'string', 'minLength': 1, 'maxLength': 800}},
                     ['decision', 'reason', 'approach'])
        return self._structured(
            prompt("strategy_review", "system"),
            dict(context, task=task, stage='strategy_review'), schema,
            lambda value: check(value, schema, 'strategy_review', allow_refs=False))

    def plan_tasks(self, task, context):
        from ..planning.plan_scope import validate_plan_scope
        from ..planning.requirement_registry import validate_bindings
        requirements = copy.deepcopy(context.get('requirements', []))
        schema = {
            "type": "object", "additionalProperties": False, "required": ["tasks"],
            "properties": {"tasks": {"type": "array", "minItems": 1, "maxItems": 12,
                                     "items": obj({
                                         "title": {"type": "string", "minLength": 1, "maxLength": 1200},
                                         "access": {"enum": ["read"] if context["read_only"] else ["read", "write"]},
                                         "spatial": {"type": "boolean"},
                                         "relationships": {"type": "boolean"},
                                         "depends_on": {"type": "array", "maxItems": 11,
                                                        "items": {"enum": [f"s{i}" for i in range(1, 13)]}},
                                         "covers": {"type": "array", "minItems": 1, "items": {"type": "string", "enum": [r['id'] for r in requirements]}},
                                         "verification": {"enum": ["inspect", "play"]},
                                     }, ["title", "access"])}},
        }
        if requirements:
            schema['properties']['tasks']['items']['required'].extend(['covers', 'verification'])
        else:
            schema['properties']['tasks']['items']['properties'].pop('covers')

        def validate(plan):
            check(plan, schema, "task_plan", allow_refs=False)
            titles = [item["title"].strip().casefold() for item in plan["tasks"]]
            if not all(titles) or len(titles) != len(set(titles)):
                raise ValueError("Provide distinct, nonempty tasks")
            if context["single_outcome"] and len(titles) != 1:
                raise ValueError("Return one task covering the complete verified outcome")
            validate_plan_scope(task, plan["tasks"])
            from ..planning.goal_graph import initialize
            initialize({'items': plan['tasks']})
            if requirements:
                validate_bindings(requirements, plan['tasks'])

        result = self._structured(
            prompt("task_plan", "system"),
            {"stage": "task_plan", "task": task, **context}, schema, validate)
        # A single write executes the original request verbatim. There is no
        # decomposition to audit, and the final outcome is still checked.
        stages = result['tasks']
        if (len(stages) == 1 and stages[0]['access'] == 'write'
                and (stages[0].get('spatial') or stages[0]['title'].strip() == task.strip())
                and stages[0].get('verification') == 'inspect' and requirements
                and all(r['verification'] == 'inspect' for r in requirements)):
            return [dict(stages[0], title=task)]
        if requirements:
            coverage_schema = obj({'requirements': arr(obj({
                'id': {'enum': [r['id'] for r in requirements]},
                'covered': {'type': 'boolean'},
                'reason': {'type': 'string', 'minLength': 1, 'maxLength': 600}},
                ['id', 'covered', 'reason']), len(requirements), len(requirements))}, ['requirements'])
            def validate_coverage(value):
                check(value, coverage_schema, 'plan_coverage', allow_refs=False)
                if sorted(r['id'] for r in value['requirements']) != sorted(r['id'] for r in requirements):
                    raise ValueError('Assess every source requirement exactly once')
            for attempt in range(3):
                review = self._structured(
                    prompt("task_plan", "coverage-review"),
                    {'stage': 'plan_coverage', 'task': task, 'requirements': copy.deepcopy(requirements),
                     'tasks': result['tasks']}, coverage_schema, validate_coverage)
                missing = [r for r in review['requirements'] if not r['covered']]
                if not missing:
                    break
                if attempt == 2:
                    raise ValueError('Plan does not cover original requirements after bounded repair: ' + '; '.join(
                        r['id'] + ' ' + r['reason'] for r in missing))
                result = self._structured(
                    prompt("task_plan", "coverage-repair"),
                    {**context, 'stage': 'task_plan_repair', 'task': task,
                     'requirements': copy.deepcopy(requirements), 'tasks': copy.deepcopy(result['tasks']),
                     'coverage_findings': copy.deepcopy(missing), 'repair_attempt': attempt + 1},
                    schema, validate)
        return [dict(item, title=item["title"].strip()) for item in result["tasks"]]

    def prepare_task(self, task, context):
        if getattr(self, '_fast_recipe', None) is not None:
            return self._fast_recipe.preparation(task)
        if context.get("play_only"):
            preparation = self.prepare_play_check(task, context)
            if preparation is not None:
                return preparation
        schemas = enrich_catalog(context["action_catalog"], task)
        probes = [meta for meta in read_catalog(schemas) if not meta["name"].startswith("system.")]
        target = actor_target(task)
        if (context.get("read_only") and not context.get("play_only") and target
                and "level.inspect" in {m["name"] for m in probes} and not context.get("expand_verification_catalog")):
            scope_schema = obj({"scope": {"enum": ["actor_record", "other"]}}, ["scope"])
            decision = self._structured(
                prompt("preparation", "actor-record-scope"),
                {"task": task, "stage": "actor_read_scope", "expected": target,
                 "record_fields": ["label", "name", "path", "class", "tags", "location", "rotation", "scale", "static_mesh", "material", "materials", "bounds"]},
                scope_schema, lambda reply: check(reply, scope_schema, "actor_read_scope", allow_refs=False))
            if decision["scope"] == "actor_record":
                return {"status": "ready", "goal": task, "criteria": [{
                    "id": "actor_record", "description": "Exact actor and requested fields",
                    "command": {"id": "actor", "action": "level.inspect", "arguments": {"actor_label": target["label"]}},
                    "path": "actors", "operator": "contains", "value": target}]}
        scope = getattr(self, '_resolved_capability_scope', None)
        scoped = scope and scope['task'] == task and scope['catalog'] == signature([m['name'] for m in schemas])
        playable = bool(scoped and scope.get('playable'))
        play_probe = next((meta for meta in schemas if meta['name'] == 'gameplay.verify_startup'), None)
        if (play_probe and (not context.get('read_only') or context.get('play_only')) and scoped
                and any(name.startswith('gameplay.') for name in scope['actions'])):
            probes.append(play_probe)
        full_probes = probes
        if scoped and not context.get('expand_verification_catalog'):
            selected_metadata = [m for m in schemas if m['name'] in scope['actions']]
            writes = [m for m in selected_metadata if m['mutates']]
            if selected_metadata and all(m.get('verification_actions') is not None for m in writes):
                names = {m['name'] for m in selected_metadata if not m['mutates']}
                names.update(c["action"] for h in context.get("history", []) if h.get("result", {}).get("success")
                             for c in h.get("document", {}).get("commands", []) if not is_mutating(c))
                non_save_writes = [m for m in writes if m['name'] != 'project.save']
                names.update(name for m in (non_save_writes or writes) for name in m['verification_actions'])
                if len(non_save_writes) < len(writes):
                    names.add('asset.inspect')
                probes = [m for m in full_probes if m['name'] in names] or full_probes
        from .scene.map_choice import map_choice
        choice = map_choice(task, context.get('history', []))
        if choice:
            retained = {m['name'] for m in probes} | {'project.inspect_state', 'gameplay.inspect_level', 'asset.inspect'}
            probes = [m for m in full_probes if m['name'] in retained]
        if not probes:
            return {"status": "unsupported", "goal": task, "reason": "No read-only actions are available to verify this task", "criteria": []}
        # This phase chooses read-back criteria, not mutation arguments. Sending
        # Blueprint edit/node schemas here wastes most of a 4k model context.
        available_mutations = [meta["name"] for meta in schemas if meta["mutates"]]
        known_classes = set(context.get('observed_actor_classes', [])) | observed_actor_classes(context.get('history', []))
        result_schemas = {meta["name"]: meta.get("result_schema", {}) for meta in probes}
        probe_catalog = [{"name": meta["name"], "description": meta["description"][:96],
                          "result_fields": result_hints(meta.get('result_schema', {})),
                          "required_arguments": meta["arguments_schema"].get("required", []),
                          "arguments": {name: {key: copy.deepcopy(value) for key, value in argument.items()
                                               if key in {'type', 'enum', 'minimum', 'maximum', 'const'}
                                               or key in {'items', 'properties', 'required', 'oneOf', 'anyOf', '$ref'}
                                               and (playable or meta['name'] != 'gameplay.verify_startup')}
                                        for name, argument in meta["arguments_schema"].get("properties", {}).items() if name != 'conflict_mode'}}
                         for meta in probes]
        instruction = (
            prompt("preparation", "system")
        )
        if playable:
            instruction = (
                prompt("preparation", "play")
            )
        wire_probes = [m for m in probes if m['name'] != 'gameplay.verify_startup'] if playable else probes
        if (not context.get('read_only') and any(m['name'] == 'level.open' for m in schemas)
                and any(word in task.casefold() for word in ('level', 'map', 'карт', 'уров', '/engine/maps/'))):
            instruction += (prompt("preparation", "map-open"))
        if choice:
            instruction += (prompt("preparation", "saved-world"))
        if len(wire_probes) > 1 and 'project.inspect_state' not in task and not choice:
            wire_probes = [m for m in wire_probes if m['name'] != 'project.inspect_state']
        schema, client_schema = preparation_schemas(wire_probes, require_concrete=(
            not context.get('read_only', False) or context.get('play_only', False)))
        if playable:
            _, client_schema = preparation_schemas(probes)
        # Discovery is independent of the acceptance-probe shortlist. A router's
        # initial choice cannot foreclose another registered read-only backend.
        inspection_metadata = [m for m in read_catalog(schemas) if not m['name'].startswith('system.')]
        discovery_names = {'backend.capabilities', 'backend.describe', 'backend.operation',
                           'graph.search_functions', 'object.describe_functions'}
        selected_names = set(scope['actions']) if scoped else set()
        for meta in schemas:
            if meta['name'] in selected_names or meta in probes:
                discovery_names.update(meta.get('discovery', []))
        inspection_names = discovery_names | selected_names | {
            'object.describe', 'object.inspect', 'level.inspect', 'level.raycast',
            'asset.search', 'asset.inspect', 'blueprint.inspect'}
        if context.get('expand_verification_catalog'):
            inspection_names.update(m['name'] for m in inspection_metadata)
        inspections = [m['name'] for m in inspection_metadata if m['name'] in inspection_names]
        # Send only missing discovery contracts. Existing probe schemas already
        # carry their argument grammar, and unrelated reads remain discoverable.
        inspection_contracts = [{'name': m['name'], 'arguments_schema': m['arguments_schema']}
                                for m in inspection_metadata
                                if m['name'] in discovery_names and m['name'] not in {p['name'] for p in probes}]
        if any(m['name'] == 'level.inspect' and 'actors[].material' in m['result_fields'] for m in probe_catalog):
            instruction += (prompt("preparation", "materials"))
            if any(m['name'] == 'level.create_primitive' and 'material' in m['arguments_schema']['properties'] for m in schemas):
                instruction += prompt("preparation", "primitive-material")
        remaining = context.get("inspection_rounds_remaining")
        batch_limit = min(self.profile['max_reads'], PREPARATION_SCHEMA['properties']['inspection']['maxItems'],
                          context.get('commands_remaining', self.profile['max_reads']))
        if remaining == 0 or batch_limit <= 0:
            inspections = []
            inspection_contracts = []
        instruction += prompt("preparation", "ready")
        if context.get('verification_obstacle'):
            instruction += prompt('preparation', 'verification-obstacle')
        if any(m['name'] == 'blueprint.inspect' and 'components[].hierarchy_known' in m['result_fields']
               for m in probe_catalog):
            instruction += prompt('preparation', 'hierarchy')
        if inspections:
            if 'level.raycast' in inspections:
                instruction += (prompt("preparation", "terrain"))
            if remaining is not None:
                instruction += prompt("preparation", "rounds", remaining=remaining)
            if context.get("repeated_inspection"):
                instruction += prompt("preparation", "repeated-reads")
            instruction += (
                prompt("preparation", "inspect", batch_limit=batch_limit)
            )
            if 'graph.search_functions' in inspections:
                instruction += (prompt("preparation", "graph-inspect"))
        else:
            instruction += (
                prompt("preparation", "inspection-exhausted")
            )
        for preparation_schema in (schema, client_schema):
            properties = preparation_schema["properties"]
            if inspections:
                properties['inspection']['maxItems'] = batch_limit
                properties["inspection"]["items"]["properties"]["action"] = {"enum": inspections}
            else:
                del properties["inspection"]
                properties["status"] = {"enum": ["ready", "unsupported", "clarify"]}
        if playable:
            play_args = copy.deepcopy(play_probe['arguments_schema'])
            play_args['required'].append('steps')
            ready = copy.deepcopy(schema)
            ready['properties']['status'] = {'const': 'ready'}
            ready['properties'].pop('inspection', None)
            ready['properties']['play'] = play_args
            ready['required'].append('play')
            schema['properties']['status']['enum'].remove('ready')
            definitions = schema.pop('$defs')
            ready.pop('$defs')
            schema = {'oneOf': [ready, schema], '$defs': definitions}

        def validate(preparation):
            if isinstance(preparation, dict) and preparation.get("status") == "inspect":
                # This branch requests read-only evidence. Preserve the original
                # task when a provider in JSON-object mode omits the goal.
                preparation.setdefault("goal", task)
            if playable and isinstance(preparation, dict) and preparation.get('status') == 'ready':
                if not isinstance(preparation.get('criteria'), list) or 'play' not in preparation:
                    raise CriteriaResponseError([{'id': 'play', 'error': 'Playable authoring requires the play test arguments.'}])
                arguments = preparation.pop('play')
                check(arguments, play_args, 'play', allow_refs=False)
                preparation['criteria'].append(play_criterion(arguments))
            if isinstance(preparation, dict) and isinstance(preparation.get("inspection"), list):
                self._assign_ids([c for c in preparation["inspection"] if isinstance(c, dict)])
            if isinstance(preparation, dict) and isinstance(preparation.get("criteria"), list):
                self._assign_ids([c["command"] for c in preparation["criteria"] if isinstance(c, dict) and isinstance(c.get("command"), dict)])
                normalize_numeric_criteria(preparation, getattr(self, "trace_callback", None))
                normalize_projections(preparation, getattr(self, 'trace_callback', None), result_schemas)
            if isinstance(preparation, dict) and preparation.get("status") == "ready" and isinstance(preparation.get("criteria"), list):
                issues = criteria_errors(preparation["criteria"], set(result_schemas), task,
                                         context.get('history', []), known_classes, result_schemas)
                if (requests_play_verification(task) or context.get('play_requested')) and not any(
                        c.get('command', {}).get('action') == 'gameplay.verify_startup'
                        for c in preparation["criteria"] if isinstance(c, dict)):
                    issues.append({'id': 'play', 'error': 'The request explicitly requires a Play test. Include gameplay.verify_startup.'})
                if issues:
                    raise CriteriaResponseError(issues[:8])
            check(preparation, client_schema, "preparation", allow_refs=False)
            validate_preparation(preparation)
            if preparation["status"] == "inspect":
                commands = preparation["inspection"]
                validate_document({"commands": commands})
                if any(is_mutating(command) for command in commands):
                    raise ValueError("Criteria inspection permits only read-only actions")
            if preparation["status"] == "ready":
                validate_criteria(preparation["criteria"], {m["name"] for m in context["action_catalog"]})
                if not context.get("read_only") and any(c["path"] == "" and c["operator"] in {"exists", "present"} for c in preparation["criteria"]):
                    raise ProviderError("A whole response existing is not evidence of completing a mutation. Check concrete fields with equals/contains/gte; exists does not compare value.")
        instruction += (prompt("preparation", "stage-readiness"))
        preparation = self._structured(instruction, {"task": task, "catalog": probe_catalog, "available_mutations": available_mutations,
                                      **({'verification_obstacle': context['verification_obstacle']}
                                         if context.get('verification_obstacle') else {}),
                                      "session_state": context.get("session_state"),
                                      **runtime_interfaces(context, selected=scope['actions'] if scoped else set()),
                                      **({"required_actor_fields": target} if target else {}),
                                      'observed_actor_classes': sorted(known_classes),
                                      'other_verification_tools': [m['name'] for m in full_probes if m not in probes],
                                      'inspection_tools': inspections,
                                      **({'inspection_contracts': inspection_contracts} if inspection_contracts else {}),
                                      "observations": context.get("history", []), "previous_task": summarize_previous_task(context.get("previous_task")),
                                      "memory": context.get("memory"), "requested_evidence": context.get("requested_evidence"), "recovery": context.get("recovery"),
                                      "stage": "playable_criteria" if playable else "criteria"}, schema, validate)
        if preparation.get('status') == 'unsupported' and len(probes) < len(full_probes):
            return self.prepare_task(task, dict(context, expand_verification_catalog=True,
                                                verification_obstacle=preparation.get('reason', '')[:600]))
        return preparation

    def next_step(self, task, context):
        self.last_step_contracts = frozenset()
        if (context.get("phase") == "action" and context.get("read_only") and not context.get("recovery")
                and len(context.get("criteria", [])) == 1 and context["criteria"][0].get("id") == "actor_record"
                and context["criteria"][0].get("value") == actor_target(task)):
            return {"status": "finish", "reason": "Read the exact actor and check its requested fields", "commands": []}
        if getattr(self, '_fast_recipe', None) is not None:
            step = self._fast_recipe.step(context)
            if step is not None:
                return step
            self._fast_recipe = None
        schemas = enrich_catalog(context["action_catalog"], task)
        routing_catalog = read_catalog(schemas) if context.get('read_only', False) else schemas
        previous = summarize_previous_task(context.get("previous_task"))
        routing_task = task
        if context.get("recovery"):
            routing_task += "\nRecovery approach: " + json.dumps(context["recovery"], ensure_ascii=False)
        if context["phase"] in {"research", "reconcile"}:
            schemas = [m for m in read_catalog(schemas) if not m["name"].startswith("system.")]
        fixed_play = context['phase'] == 'action' and any(
            c.get('command', {}).get('action') == 'gameplay.verify_startup' for c in context.get('criteria', []))
        if fixed_play and not context.get('play_only'):
            # Finish already runs this exact check. Its large stimulus grammar
            # must not crowd authoring operations out of the action window.
            schemas = [m for m in schemas if m['name'] != 'gameplay.verify_startup']
        if context['phase'] == 'action':
            schemas = allowed_catalog(schemas, context.get('active_plan'))
            if context.get('read_only'):
                schemas = read_catalog(schemas)
        phase_catalog = schemas
        cap = self.profile['catalog_size'] if self.profile['catalog_mode'] == 'fixed' else None
        budget_context = {k: context[k] for k in ('history', 'criteria', 'active_plan', 'objective',
                          'project_knowledge', 'decision_feedback', 'compaction') if k in context}
        budget_context['task'] = task
        limit = catalog_limit(phase_catalog, self.profile, budget_context, explicit_limit=cap)
        selected = {m['name'] for m in routing_catalog}
        playable = False
        spatial = False
        explicit_play = (requests_play_verification(task) or context.get('play_requested', False)) and (
            not context.get('read_only') or context.get('play_only'))
        stage = getattr(self, 'prompt_context', None) or {}
        defer_play = (stage.get('current_task') == task and stage.get('verification') == 'inspect'
                      and stage.get('later_play') and not explicit_play and 'gameplay.verify_startup' not in task)
        if explicit_play:
            selected.add('gameplay.verify_startup')
        known = context.get('known_help', {})
        learned = {item['name'] for item in context.get('learned_contracts', [])}
        preferred = preferred_actions(routing_catalog, task)
        discovery = context.get('discovery', {})
        stalled = context.get('authoring_focus') if context['phase'] == 'action' else None
        focus = discovery.get('focus', False) or bool(stalled)
        objective = context.get('objective') or {}
        requested = context.get('tool_help', {}).get('name')
        requested_actions = [requested] if requested else context.get('tool_help', {}).get('requested_actions', [])
        repair = [*context.get('repair', {}).get('actions', []),
                  *((context.get('decision_feedback') or {}).get('missing_contracts', []))]
        required = (context.get('authoring_tools') or {}).get('required', [])
        known_names = ([requested] if requested else []) + [v['name'] for v in known.values()
                                                            if v.get('name') and v['name'] not in learned]
        # A previous search result is not a permanent tool selection. Only
        # the current search may influence the bounded catalog.
        known_names += [m['name'] for m in context.get('tool_help', {}).get('matches', []) if m.get('name')]
        phase_read_only = context.get('read_only', False) or context['phase'] in {'research', 'reconcile'}
        if not phase_read_only and not context.get('play_only') and not requested_actions:
            feedback = context.get('decision_feedback') or {}
            reads = [r['action'] for r in feedback.get('repeated_read', {}).get('observations', [])]
            reads.extend(f['observed_by'] for f in feedback.get('unmet_in_observations', []))
            requested_actions = feedback.get('missing_contracts') or authoring_contracts(
                phase_catalog, reads, context.get('active_plan'))
            if not requested_actions and context.get('history'):
                last = context['history'][-1]
                if last.get('phase') == 'action' and last.get('result', {}).get('success'):
                    # Preserve the workflow after a successful operation. The
                    # next step often needs a companion tool, e.g. wiring a node.
                    performed = {c['action'] for c in last.get('document', {}).get('commands', [])}
                    for read, group in AUTHORING_GROUPS.items():
                        if read in performed or performed.intersection(group):
                            requested_actions = authoring_contracts(phase_catalog, [read], context.get('active_plan'))
                            break
        if (context.get('play_only') and context.get('host_discovery')
                and context["phase"] in {"research", "reconcile"} and self.profile['automatic_discovery']):
            selected = {'gameplay.verify_startup'}
            schemas = resolve_selection(phase_catalog, selected, read_only=True, limit=limit)
        elif len(json.dumps(compact_catalog(routing_catalog))) > 12000 or len(phase_catalog) > limit:
            _, headers = connection_settings(self.endpoint, self.api_key)
            # Preserve a selection until the task, phase, error, explicit help,
            # object identities or capabilities change. Reads after writes remain
            # legal; this cache eliminates discovery requests, not native reads.
            route_state = {'task': routing_task, 'previous_task': previous, 'available': signature(routing_catalog),
                           'project_rules': (getattr(self, 'project_instructions', None) or {}).get('sha256'),
                           'runtime_revision': context.get('control_state', {}).get('backend_revision', signature(context.get('capabilities', {}))),
                           'read_only': context.get('read_only', False)}
            cache_key = json.dumps(route_state, sort_keys=True, ensure_ascii=False)
            if cache_key in self._routing_cache:
                selected = self._routing_cache[cache_key]
            elif known_names and (context.get('read_only', False) or any(m['mutates'] and m['name'] in known_names for m in routing_catalog)):
                selected = set(known_names)
            else:
                self._routing_cache[cache_key] = self._select_actions(
                    routing_task + '\nResolve capabilities for the entire task, including permitted mutations. Execution phases are enforced separately.',
                    routing_catalog, headers, **({'previous_task': previous} if previous else {}))
                if len(self._routing_cache) > 32:
                    self._routing_cache.pop(next(iter(self._routing_cache)))
                selected = self._routing_cache[cache_key]
            spatial = getattr(selected, 'spatial', False)
            missing = getattr(selected, 'missing_capability', None)
            if missing and not repair:
                return {'status': 'unsupported', 'reason': AUTHORING_GAPS[missing], 'commands': []}
            playable = (getattr(selected, 'playable', False) and not context.get('read_only')
                        and not defer_play and not editor_only_request(task))
            if playable and not any(m['name'] == 'gameplay.verify_startup' for m in routing_catalog):
                return {'status': 'unsupported', 'reason': 'This project cannot run isolated Play verification for the requested gameplay.', 'commands': []}
            if explicit_play or playable:
                selected = set(selected) | {'gameplay.verify_startup'}
            explicit_tools = {m["name"] for m in routing_catalog if m["name"] in task}
            target = actor_target(task)
            if target and "level.inspect" in {m["name"] for m in routing_catalog}:
                explicit_tools.add("level.inspect")
            selected = set(selected) | explicit_tools | set(preferred)
            known_names.extend(sorted(learned & selected))
            if defer_play or (not explicit_play and not playable and editor_only_request(task)
                              and 'gameplay.verify_startup' not in explicit_tools):
                selected.discard('gameplay.verify_startup')
            remaining_checks = context.get('control_state', {}).get('remaining_checks')
            matched = set(context.get('observed_matches', []))
            routing_criteria = [c for c in context.get('criteria', []) if c['id'] not in matched
                                and (remaining_checks is None or c['id'] in remaining_checks)]
            current = set(objective.get('checks', []))
            if current:
                routing_criteria.sort(key=lambda c: c['id'] not in current)
            if stalled and not phase_read_only:
                # Prefer actual write contracts over more lookups, including
                # those discovered in the current request for tool help.
                active = next((i for i in (context.get('active_plan') or {}).get('items', [])
                               if i['status'] != 'verified'), None)
                writes = {m['name'] for m in phase_catalog if m['mutates']}
                if active:
                    writes.intersection_update(active['writes'])
                recent = authoring_contracts(phase_catalog, stalled.get('recent_actions', []),
                                             context.get('active_plan'))
                candidates = [*required, *requested_actions, *recent, *preferred, *sorted(selected), *known_names]
                requested_actions = list(dict.fromkeys(n for n in candidates if n in writes))[
                    :max(1, limit // 2)]
                phase_catalog = [m for m in phase_catalog if not m['mutates'] or m['name'] in writes]
            if not phase_read_only:
                # Resolve an explicit missing contract first, then retain the
                # active operation across unrelated inspections and routing.
                explicit = [requested] if requested else context.get('tool_help', {}).get('requested_actions', [])
                requested_actions = list(dict.fromkeys([*repair, *explicit, *required, *requested_actions]))
            schemas = resolve_selection(phase_catalog, selected, task=task, criteria=routing_criteria, requested=requested_actions,
                                        known=[*sorted(explicit_tools), *known_names], read_only=phase_read_only, limit=limit)
        schemas = select_catalog(schemas, [*repair, *requested_actions, *required] if not phase_read_only else [],
                                 self.profile, budget_context, explicit_limit=cap)
        names = {m["name"] for m in schemas}
        switchable = sorted({m['name'] for m in phase_catalog} - names) if (
            stalled and stalled.get('allow_contract_request')) else []
        # A remembered schema outside this window can be brought back with help.
        # Only reject duplicate lookups for contracts actually visible here.
        visible_help = {key: value for key, value in known.items() if key not in learned or key in names}
        self._resolved_capability_scope = {'task': task, 'catalog': signature([m['name'] for m in enrich_catalog(context['action_catalog'], task)]), 'actions': set(selected), 'playable': playable, 'spatial': spatial}
        if not names:
            return {"status": "unsupported", "reason": "No supported actions for this task", "commands": []}
        if self.profile['automatic_discovery'] and context.get('host_discovery') and context['phase'] in {'research', 'reconcile'}:
            commands = []
            seen = set()
            if context['phase'] == 'reconcile' and context.get('continuation'):
                # Only reissue validated, previously successful read probes from
                # fixed criteria. A checkpoint cannot supply executable commands.
                from ..recovery.read_progress import STABLE_READS
                refresh = set(context['continuation']['refresh_criteria'])
                live = {m['name']: m['arguments_schema'] for m in phase_catalog
                        if not m['mutates'] and m['name'] in STABLE_READS | {'gameplay.inspect_level'}}
                for criterion in context.get('criteria', []):
                    probe = criterion['command']
                    if criterion['id'] not in refresh or probe['action'] not in live or probe.get('condition'):
                        continue
                    command = dict(copy.deepcopy(probe), id='refresh_' + str(len(commands) + 1))
                    try:
                        check(command.get('arguments', {}), live[command['action']], command['action'], allow_refs=False)
                        validate_document({'commands': [command]})
                    except ValueError:
                        continue
                    commands.append(command)
                    if len(commands) >= self.profile['max_reads']:
                        break
                if commands:
                    return {'status': 'act', 'reason': 'Refresh previously inspected acceptance targets', 'commands': commands}
            permitted = {m['name'] for m in schemas if not m['mutates']}
            priority = ['gameplay.verify_startup'] if playable else []
            probes = [probe for action in priority for probe in ACTION_METADATA[action]['discovery_probes']]
            target = actor_target(task)
            if target:
                probes.append({"action": "level.inspect", "arguments": {"actor_label": target["label"]}})
            if playable:
                probes.append({'action': 'asset.search', 'arguments': {'path': '/Game', 'limit': 30}})
            probes.extend(probe for action in sorted(selected - set(priority))
                          for probe in ACTION_METADATA.get(action, {}).get('discovery_probes', []))
            for probe in probes:
                key = signature(probe)
                if probe['action'] not in permitted or key in seen or len(commands) >= self.profile['max_reads']:
                    continue
                command = dict(copy.deepcopy(probe), id='discover_' + str(len(commands) + 1))
                try:
                    validate_document({'commands': [command]})
                except ValueError:
                    continue
                seen.add(key)
                commands.append(command)
            if commands:
                if getattr(self, 'trace_callback', None):
                    self.trace_callback({'kind': 'discovery_plan', 'source': 'registered tool prerequisites', 'commands': commands})
                return {'status': 'act', 'reason': 'Inspect registered prerequisites before planning edits', 'commands': commands}
        memory_available = not focus and bool(context.get("memory")) and context["phase"] == "action"
        behavior = (context.get('behavior_enabled') and not phase_read_only and
                    any(n.startswith('blueprint.graph.') for n in names))
        checkpoint = bool(context.get('play_checkpoint') and not phase_read_only)
        schema = step_schema(probe_command_schema(schemas) if phase_read_only else command_schema(names, schemas),
                             memory_available, bool(context.get("team_enabled")), discovery=not focus or bool(switchable),
                             behavior=BEHAVIOR_SCHEMA if behavior else None, checkpoint=checkpoint,
                             external=(context.get('session_state') or {}).get('external_tools') if not stalled and not phase_read_only else None)
        if stalled:
            schema['oneOf'] = [v for v in schema['oneOf'] if v['properties']['status']['const']
                               in {'act', 'finish', 'unsupported', 'clarify', 'help', 'behavior', 'checkpoint'}]
            for variant in schema['oneOf']:
                if variant['properties']['status']['const'] == 'help':
                    variant['properties']['help_query'] = {'type': 'string', 'enum': switchable}
        instruction = (
            prompt("step", "system")
        )
        instruction += prompt("step", "historical-memory")
        if context.get('verification_gaps'):
            instruction += prompt('step', 'verification-gaps')
        if context.get("team_enabled") and context.get("phase") == "action":
            instruction += (prompt("step", "team"))
        if behavior:
            instruction += (prompt("step", "behavior")
                            + BEHAVIOR_GUIDE)
        if checkpoint:
            instruction += (prompt("step", "checkpoint"))
        if context.get('project_state'):
            instruction += (prompt("step", "project-state"))
        if objective:
            instruction += (prompt("step", "objective"))
        if stalled:
            instruction += (prompt("step", "authoring-stalled"))
            if stalled['allow_targeted_read']:
                instruction += prompt("step", "final-read")
            else:
                instruction += prompt("step", "no-reads")
        if fixed_play:
            instruction += (prompt("step", "play"))
        if context.get('observed_matches'):
            instruction += (prompt("step", "matches"))
        if context.get('repair'):
            instruction += (prompt("step", "recovery-inspection"))
        if switchable:
            instruction += (prompt("step", "missing-tool"))
        elif focus:
            instruction += (prompt("step", "discovery-paused"))
        else:
            instruction += (prompt("step", "partial-catalog"))
        if set(preferred) & names:
            instruction += prompt("step", "direct-actions")
            if 'level.create_primitive' in preferred:
                instruction += prompt("step", "built-in-geometry")
        instruction += prompt("step", "known-contracts")
        if context.get('pending_proposal'):
            instruction += prompt("step", "pending-proposal")
        if memory_available:
            instruction += prompt("step", "memory-recall")
            instruction += prompt("step", "memory-archive")
        if context.get('decision_feedback'):
            instruction += (
                prompt("step", "decision-feedback"))
        if context.get('active_plan') and not stalled:
            instruction += (prompt("step", "milestones"))
        if (context.get('session_state') or {}).get('external_tools') and not stalled and not phase_read_only:
            instruction += (prompt("step", "external"))
        def validate(step):
            if isinstance(step, dict):
                self._assign_ids(step.get("commands"))
            adapt_step(step, phase=context["phase"], criteria=context.get("criteria"), catalog=context["action_catalog"],
                       memory=memory_available, record=getattr(self, "trace_callback", None))
            switching = bool(switchable and isinstance(step, dict) and step.get('status') == 'help'
                             and step.get('help_query') in switchable)
            if focus and not switching and isinstance(step, dict) and step.get('status') in {'help', 'recall'}:
                raise ValueError("Local lookups paused. Use a supplied contract or report the concrete blocker.")
            resolved = step if switching else resolve_known_help(
                step, schemas, visible_help, context['phase'], getattr(self, 'trace_callback', None))
            if resolved is not step:
                step.clear()
                step.update(resolved)
            validate_step(step, schema, task=task, phase=context["phase"], available=names)
            if step["status"] == "act":
                self.validate_plan(step, list(names))
                if stalled and not any(is_mutating(c) for c in step['commands']):
                    if not stalled['allow_targeted_read'] or len(step['commands']) > 1:
                        raise ValueError('Research limit reached. Propose a supported edit, finish for checks, '
                                         'or identify the precise missing prerequisite.')
                from ..policy import authorize
                authorize({'commands': step['commands']}, names, read_only=context.get('read_only', False),
                          reconcile=context['phase'] in {'research', 'reconcile'},
                          max_mutations=self.profile['max_mutations'], max_reads=self.profile['max_reads'])
        self.last_step_contracts = frozenset(names)
        return self._structured(instruction, {"task": task, "catalog": compact_catalog(schemas),
                                'session_state': context.get('session_state'),
                                'transition': context.get('transition'),
                                **runtime_interfaces(context, selected=names),
                                **{k: context[k] for k in ('team_roster', 'team_result', 'project_knowledge') if context.get(k)},
                                'workflow_skills': workflow_guidance(schemas),
                                'capability_resolution': capability_view(context['action_catalog'], context['phase'], context.get('read_only', False), names, compact=True),
                                'known_contracts': sorted(names),
                                **{k: context[k] for k in ('project_state', 'play_checkpoint', 'implementation_feedback')
                                   if context.get(k)},
                                **({'repair': context['repair']} if context.get('repair') else {}),
                                **({'objective_contracts': {'visible': [n for n in required if n in names],
                                      'deferred': [n for n in required if n not in names]}} if required else {}),
                                **({'direct_actions': [a for a in preferred if a in names]} if preferred else {}),
                                **({'discovery': discovery} if discovery else {}),
                                'control_state': {k: v for k, v in (context.get('control_state') or {}).items() if k not in {'basis', 'backend_revision'}},
                                "tool_directory": tool_directory(enrich_catalog(context["action_catalog"])),
                                "tool_help": {key: value for key, value in (context.get("tool_help") or {}).items() if key != "arguments_schema"},
                                "examples": examples_for(task, schemas, context["phase"], context.get("execution_feedback")),
                                "execution_feedback": context.get("execution_feedback"),
                                **({'decision_feedback': context['decision_feedback']} if context.get('decision_feedback') else {}),
                                "recovery": context.get("recovery"), "probe_overrides": context.get("probe_overrides", {}),
                                'confirmed_changes': context.get('confirmed_changes', []),
                                **({'verification_gaps': context['verification_gaps']}
                                   if context.get('verification_gaps') else {}),
                                **({'pending_proposal': context['pending_proposal']} if context.get('pending_proposal') else {}),
                                'archive_references': context.get('archive_references', []),
                                'active_plan': context.get('active_plan'), 'session_lineage': context.get('session_lineage'),
                                **({'continuation': context['continuation']} if context.get('continuation') else {}),
                                **({'observed_matches': context['observed_matches']} if context.get('observed_matches') else {}),
                                **({'objective': objective} if objective else {}),
                                **({'authoring_focus': stalled} if stalled else {}),
                                'compaction': context.get('compaction'),
                                **{key: context[key] for key in ("phase", "criteria", "history", "steps_remaining", "read_only")},
                                "previous_task": previous,
                                "memory": context.get("memory"), "requested_evidence": context.get("requested_evidence"),
                                "working_summary": context.get("working_summary"),
                                "commands_remaining": context.get("commands_remaining"), "seconds_remaining": context.get("seconds_remaining")}, schema, validate)

    def prepare_fast_path(self, task, context):
        from .recipes import intent_schema, Recipe, fast_eligible
        self._fast_recipe = None
        if not self.profile['fast_path'] or not fast_eligible(task) or requests_play_verification(task):
            return
        schema = intent_schema(task, context.get('read_only', False))
        def validate(intent):
            if intent == {'operation': 'fallback'}:
                return
            Recipe(intent, task, {m['name'] for m in context['action_catalog']}, context.get('read_only', False))
        attempts = self.max_corrections
        try:
            self.max_corrections = 0
            intent = self._structured(
                prompt("intent", "system"),
                {'task': task, 'read_only': context.get('read_only', False), 'stage': 'intent'}, schema, validate)
            if intent.get('operation') != 'fallback':
                self._fast_recipe = Recipe(intent, task, {m['name'] for m in context['action_catalog']}, context.get('read_only', False))
        except PlanningFailure:
            self._fast_recipe = None
        finally:
            self.max_corrections = attempts

    def review_retry(self, task, command, failure, inspection):
        """One reviewed decision after a failed, side-effect-free actor placement."""
        schema = {'type': 'object', 'properties': {
            'reason': {'type': 'string', 'minLength': 1, 'maxLength': 300},
            'decision': {'enum': ['retry', 'replan', 'stop']}},
            'required': ['reason', 'decision'], 'additionalProperties': False}
        return self._structured(
            prompt("retry_review", "system"),
            {'stage': 'plan_review', 'task': task, 'command': command, 'failure': failure, 'inspection': inspection},
            schema, lambda value: check(value, schema, 'retry review', allow_refs=False))

    def recover_step(self, task, context, failure):
        recipe = getattr(self, '_fast_recipe', None)
        if recipe is not None and recipe.operation == 'folder' and recipe.issued and not recipe.folder_retry_used and failure.get('category') == 'execution':
            recipe.folder_retry = True
            return {'strategy': 'inspect', 'reason': 'Verify the exact directory after a known failure before one idempotent retry', 'commands': copy.deepcopy(recipe.reads)}
        self._fast_recipe = None
        """A small independent decision, rather than retrying the same failed prompt."""
        probes = [m for m in read_catalog(enrich_catalog(context["action_catalog"], task)) if not m["name"].startswith("system.")]
        failed_actions = {c.get('action') for c in failure.get('commands', []) if isinstance(c, dict)}
        if failed_actions and failed_actions.issubset({'level.spawn_actor', 'level.create_primitive'}):
            selected = [m for m in probes if m['name'] in {'level.inspect', 'asset.inspect', 'asset.search', 'level.raycast'}]
            probes = selected or probes
        stalled = failure.get('category') == 'stagnation'
        candidates = [m['name'] for m in context['action_catalog']
                      if not m['name'].startswith('system.') and m['name'] != 'gameplay.verify_startup'
                      and (not context.get('read_only') or not m['mutates'])]
        variants = []
        for strategy in ("inspect", "help", "replan", "revise_probe", "stop"):
            # The normal action loop can inspect a different target after
            # replanning. Repeating discovery inside stagnation recovery
            # bypasses its progress checks and spends the recovery budget.
            if stalled and strategy not in {'replan', 'stop'}:
                continue
            props = {"strategy": {"const": strategy}, "reason": {"type": "string", "minLength": 1}}
            required = ["strategy", "reason"]
            if strategy == "inspect":
                if not probes:
                    continue
                props["commands"] = {"type": "array", "minItems": 1, "maxItems": 2,
                                      "items": probe_command_schema(probes)}
                required.append("commands")
            elif strategy == "help":
                props["help_query"] = {"type": "string", "minLength": 1, "maxLength": 200}
                required.append("help_query")
            elif strategy == "replan":
                props["approach"] = {"type": "string", "minLength": 1, "maxLength": 600}
                required.append("approach")
                if stalled and candidates:
                    props['next_actions'] = arr({'enum': candidates}, 1, self.profile['catalog_size'])
                    required.append('next_actions')
            elif strategy == "revise_probe":
                props.update(criterion_id={"type": "string", "minLength": 1}, arguments={"type": "object", "minProperties": 1,
                             "properties": {"query": {"type": "string"}, "limit": {"type": "integer", "minimum": 1, "maximum": 5000},
                                            "offset": {"type": "integer", "minimum": 0}, "selected_only": {"type": "boolean"}}, "additionalProperties": False})
                required.extend(["criterion_id", "arguments"])
            variants.append({"type": "object", "properties": props, "required": required, "additionalProperties": False})
        def validate(decision):
            if not isinstance(decision, dict):
                raise ValueError("Recovery must be an object")
            variant = next((v for v in variants if v["properties"]["strategy"]["const"] == decision.get("strategy")), None)
            if variant is None:
                raise ValueError("Unknown recovery strategy")
            if decision["strategy"] == "inspect" and isinstance(decision.get("commands"), list):
                self._assign_ids([command for command in decision["commands"] if isinstance(command, dict)])
            for key, spec in variant['properties'].items():
                value = decision.get(key)
                if isinstance(value, str) and 'maxLength' in spec and len(value) > spec['maxLength']:
                    raise ValueError(prompt("recovery", "length-repair", field=key,
                                            length=len(value), maximum=spec['maxLength']))
            check(decision, variant, "recovery", allow_refs=False)
            if decision["strategy"] == "inspect":
                validate_document({"commands": decision["commands"]})
                if any(is_mutating(c) or c["action"] not in {m["name"] for m in probes} for c in decision["commands"]):
                    raise ValueError("Recovery inspection must use available read-only tools")
        forms = {v['properties']['strategy']['const']: v['required'] for v in variants}
        instruction = (
            prompt("recovery", "system")
            + json.dumps(forms) + prompt("recovery", "inspections")
        )
        if stalled:
            instruction = (
                prompt("recovery", "repeated-reads"))
        return self._structured(instruction, {"stage": "recovery", "task": task, "failure": compact_observations(failure, limit=2),
                                'session_state': context.get('session_state'),
                                'transition': context.get('transition'),
                                "criteria": context.get("criteria", []), "probe_overrides": context.get("probe_overrides", {}),
                                "verification_gaps": context.get("verification_gaps", []),
                                "observations": context.get("history", []), "catalog": [] if stalled else compact_catalog(probes),
                                "completed_changes": context.get("completed_changes", []),
                                "remaining_recoveries": context.get("remaining_recoveries")}, {"oneOf": variants}, validate)

    def _assign_ids(self, commands):
        assigned = assign_missing_command_ids(commands)
        sink = getattr(self, "trace_callback", None)
        if assigned and sink:
            sink({"kind": "model_normalization", "assigned_command_ids": assigned})

    def _structured(self, instruction, context, schema, validator):
        import re
        _, headers = connection_settings(self.endpoint, self.api_key)
        context = dict(context)
        if context.get('session_state'):
            instruction += (prompt("structured_response", "session-state"))
        if (context.get('session_state') or {}).get('strategy'):
            instruction += (prompt("structured_response", "revised-strategy"))
        if (context.get('session_state') or {}).get('conflicting_observations'):
            instruction += prompt("structured_response", "contradictory-observations")
        if (context.get('session_state') or {}).get('untrusted_tool_observations'):
            instruction += prompt("structured_response", "untrusted-tool-output")
        if (context.get('session_state') or {}).get('recent_visual_reviews'):
            instruction += prompt("structured_response", "visual-reviews")
        if getattr(self, "prompt_context", None) and context.get('stage') != 'original_requirements':
            context["prompt_plan"] = self.prompt_context
            instruction += (prompt("structured_response", "scope"))
            if self.prompt_context.get('ungrounded_source_rules'):
                instruction += (prompt("structured_response", "grounded-requirements"))
        if (context.get('stage', 'step') in {'criteria', 'scene_plan', 'plan_review', 'step', 'routing'}
                and re.search(r'запомн|remember|for future (?:use|construction)', context.get('task', ''), re.I)
                and re.search(r'координат|центр|позици|coordina|position|cent(?:er|re)', context.get('task', ''), re.I)):
            instruction += (
                prompt("structured_response", "task-history")
            )
        from .recipes import explicit_requirements
        from .scene.map_choice import map_choice, resolved_text
        task = context.get('task', '')
        choice = map_choice(task, context.get('observations') or context.get('history') or [])
        targets = explicit_requirements(resolved_text(task, choice) if choice else task)
        context['critical_state'] = {'original_task': context.get('task'), 'exact_targets': targets,
                                     'fixed_requirements': context.get('criteria', []), 'phase': context.get('phase'),
                                     'last_error': context.get('recovery'), 'confirmed_changes': context.get('confirmed_changes', [])}
        if choice:
            context['critical_state']['map_choice'] = {k: choice[k] for k in ('world', 'fallback')}
        instruction = prompt("structured_response", "json-only") + (GUIDE if context.get('stage') not in {'routing', 'task_plan', 'intent', 'scene_plan', 'spatial_plan', 'spatial_review', 'blueprint_plan', 'authoring_gate', 'plan_review', 'play_criteria', 'playable_criteria'} else '') + "\n" + instruction
        context["harness_guide_version"] = GUIDE_VERSION
        for key in ("history", "observations"):
            if key in context:
                context[key] = recent_observations(context[key], limit=2 if context.get("stage") == "recovery" else 4,
                                                   targets=[context.get('task', ''), json.dumps(context.get('criteria', []), ensure_ascii=False)])
        if context.get("previous_task"):
            context["previous_task"] = summarize_previous_task(context["previous_task"])
        messages = [{"role": "system", "content": instruction}, {"role": "user", "content": json.dumps(context, ensure_ascii=False, separators=(",", ":"))}]
        previous_response = None
        for attempt in range(self.max_corrections + 1):
            wire_messages = list(messages)
            if previous_response is not None:
                wire_messages.insert(2, {'role': 'assistant', 'content': previous_response})
            payload = {"model": self.model, "temperature": 0, "response_format": {"type": "json_object"}, "messages": wire_messages}
            body = self._request_safe(payload, headers, output_schema=schema)
            choices = body.get("choices", []) if isinstance(body, dict) else []
            choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
            if choice.get("finish_reason") == "length":
                usage = body.get("usage", {})
                window = usage.get("total_tokens", "unknown")
                if attempt == self.max_corrections:
                    raise PlanningFailure("Model output was truncated by its context/output limit (total_tokens={}). No partial JSON was executed. Increase the model context or output limit.".format(window), "context_limit")
                if isinstance(usage, dict) and usage.get('completion_tokens', 0) >= self.profile['max_output_tokens']:
                    raise PlanningFailure('Generation reached configured max_output_tokens; increase it in /profile or reduce step size. No partial commands executed.', 'output_length')
                for key in ("history", "observations"):
                    if key in context:
                        context[key] = recent_observations(context[key], limit=1)
                if context.get("memory") and not context.get("requested_evidence"):
                    context["memory"] = {"notice": "Persistent project memory is available via recall; details omitted for context space",
                                         "pending_requests": context["memory"].get("pending_requests", [])}
                context.pop("examples", None)
                # Retain the full original task, fixed criteria, and argument schemas.
                # Retry with less evidence, not with the broken partial answer appended.
                messages = [{"role": "system", "content": instruction},
                            {"role": "user", "content": json.dumps(context, ensure_ascii=False, separators=(",", ":"))}]
                sink = getattr(self, "trace_callback", None)
                if sink:
                    sink({"kind": "context_compaction", "reason": "output_truncated", "usage": usage})
                continue
            try:
                result = self._parse_plan(body)
                validator(result)
                if self._previous_call:
                    self._previous_call[1].update(status='validated', execution='not_submitted')
                selected_format = getattr(self, '_preferred_response_format', None)
                if selected_format:
                    self.server_capabilities[selected_format] = 'validated_response'
                return result
            except (ValueError, ProviderError) as exc:
                # Retain exactly one candidate, so correction preserves its
                # decisions without accumulating an unbounded repair transcript.
                try:
                    previous_response = json.dumps(self._parse_plan(body), ensure_ascii=False, separators=(',', ':'))
                except (ValueError, ProviderError):
                    previous_response = None
                if getattr(exc, 'category', None) in {'refusal', 'http_api', 'permissions', 'timeout'}:
                    raise
                sink = getattr(self, "trace_callback", None)
                if sink:
                    sink({"kind": "model_validation_error", "stage": context.get("stage", "step"),
                          "attempt": attempt + 1, "will_retry": attempt < self.max_corrections,
                          "category": getattr(exc, 'category', getattr(exc, 'code', 'business_invariant')),
                          "error": str(exc), "issues": getattr(exc, "issues", [])})
                if attempt == self.max_corrections:
                    error = PlanningFailure("Agent response rejected: " + str(exc), context.get("stage", "step"))
                    error.category = getattr(exc, 'category', 'schema_validation')
                    raise error from exc
                if context.get("stage") in {"spatial_plan", "spatial_review"}:
                    messages = messages[:2] + [{"role": "user", "content": json.dumps({
                        "instruction": prompt("structured_response", "spatial-repair"),
                        "issue": str(exc)}, ensure_ascii=False)}]
                    continue
                if context.get("stage") == "routing":
                    messages = messages[:2] + [{"role": "user", "content": json.dumps({
                        "instruction": prompt("structured_response", "selection-repair"),
                        "validation_error": str(exc)}, ensure_ascii=False)}]
                    continue
                if context.get("stage") == "task_plan":
                    messages = messages[:2] + [{"role": "user", "content": prompt("structured_response", "task-plan-repair", error=exc)}]
                    continue
                if context.get("stage") == "criteria":
                    # Never echo the malformed JSONPath as a template to copy.
                    # A focused repair uses the original task/catalog and all errors.
                    if getattr(self, "_preferred_response_format", None) != "text":
                        self._preferred_response_format = "json_schema"
                    repair = {"instruction": prompt("structured_response", "preparation-repair"),
                              "issues": getattr(exc, "issues", [{"error": str(exc)}]),
                              "valid_forms": [
                                  {"path": "actors", "operator": "contains", "value": {"label": "ExactLabel"}},
                                  {"path": "total", "operator": "gte", "value": 1}],
                              "notice": "These forms demonstrate syntax only. Verify requested functionality using relevant evidence."}
                    messages = messages[:2] + [{"role": "user", "content": json.dumps(repair, ensure_ascii=False)}]
                    continue
                if context.get("stage") == "recovery":
                    messages = messages[:2] + [{"role": "user", "content": json.dumps({
                        "instruction": prompt("structured_response", "recovery-repair"),
                        "validation_error": str(exc)}, ensure_ascii=False)}]
                    continue
                messages = messages[:2] + [{"role": "user", "content": json.dumps({
                    "instruction": prompt("structured_response", "generic-repair"),
                    "validation_error": str(exc)}, ensure_ascii=False)}]
        raise ProviderError("Agent response rejected")

    def _request_safe(self, payload: Dict[str, Any], headers: Dict[str, str], catalog=None, output_schema=None) -> Dict[str, Any]:
        try:
            return self._request_primary(payload, headers, catalog, output_schema)
        except ProviderError as exc:
            fallback = self.profile.get('fallback_model')
            if (not fallback or fallback == self.model or getattr(self, '_probing', False)
                    or getattr(exc, 'http_status', None) not in {502, 503, 504}):
                raise
            from ..providers.routing import worker
            alternate = worker(self, fallback)
            alternate.profile['fallback_model'] = None
            alternate.metrics = self.metrics
            self.metrics['fallbacks'] += 1
            if getattr(self, 'trace_callback', None):
                self.trace_callback(dict(kind='model_failover', previous=self.model, model=fallback,
                                         http_status=exc.http_status))
            return alternate._request_safe(dict(payload, model=fallback), headers, catalog, output_schema)

    def _request_primary(self, payload, headers, catalog, output_schema):
        from ..instructions import with_instructions
        payload = with_instructions(payload, getattr(self, "project_instructions", None))
        identity = self._profile_identity()
        if getattr(self, '_capability_identity', None) != identity:
            self._restore_format_rejections(identity)
        metadata_identity = (self.endpoint, self.model)
        if self.profile['server_kind'] == 'lmstudio' and (getattr(self, '_model_info_identity', None) != metadata_identity or time.monotonic() - getattr(self, '_model_info_at', 0) >= 3600):
            info = model_info(endpoint=self.endpoint, model=self.model, api_key=self.api_key, timeout=min(self.timeout, 5))
            if info['server_context'] is None:
                raise ProviderError('Selected model has no loaded context; load it explicitly before running a task')
            self.profile = validate_profile(dict(self.profile, server_context=info['server_context'], advertised_context=info['advertised_context']))
            self.server_capabilities['model_info'] = info
            self._model_info_identity = metadata_identity
            self._model_info_at = time.monotonic()
        if self.profile['probe_schema'] and not getattr(self, '_probing', False):
            self.probe_capabilities(headers=headers)
        schema = output_schema or {"type": "object", "properties": {
            "format_version": {"type": "string", "enum": ["1.0"]},
            "commands": {"type": "array", "items": {"type": "object", "properties": {
                "id": {"type": "string"}, "action": {"type": "string", "enum": list(catalog or [])},
                "arguments": {"type": "object"}, "depends_on": {"type": "array", "items": {"type": "string"}}},
                "required": ["id", "action", "arguments"]}}}, "required": ["format_version", "commands"]}
        import hashlib
        from ..diagnostics.observability import redact, estimate_tokens
        identity = self._profile_identity()
        if getattr(self, '_capability_identity', None) != identity:
            self._restore_format_rejections(identity)
        from ..providers.dialect import (typed_schema, attach_contract, has_optional_fields, shared_schema,
                                        schema_rejection_features, schema_keywords, provider_schema as project_provider_schema)
        from ..context import context_limits
        base_schema = project_provider_schema(wire_schema(schema))
        provider_schema = typed_schema(base_schema)
        window, reserve = context_limits(self.profile)
        # Redundant literal type hints must not displace evidence or response space.
        if estimate_tokens(dict(payload, response_format={'type': 'json_schema', 'json_schema': {
                'name': 'unreal_output', 'schema': provider_schema}})) + reserve > window:
            # Share repeated argument contracts before dropping observations.
            # Keep the original form when $defs would cost more than it saves.
            provider_schema = min((base_schema, shared_schema(base_schema)), key=estimate_tokens)
        serialized_schema = json.dumps(provider_schema, sort_keys=True, separators=(',', ':'))
        signature = hashlib.sha256(serialized_schema.encode()).hexdigest()
        schema_features = set()
        if has_optional_fields(provider_schema):
            schema_features.add('object:optional_fields')
        keywords = schema_keywords(provider_schema)
        if provider_schema.get('type') != 'object':
            schema_features.add('root:non_object')
        complex_schema = bool(schema_features or keywords.intersection(
            {'anyOf', 'allOf', 'oneOf', '$ref', 'minProperties', 'maxProperties'}))
        schema_features.update('keyword:' + name for name in keywords)
        mode = self.profile['response_format']
        formats = ['json_schema', 'json_object'] if mode == 'auto' else [mode]
        # A generic rejection cannot identify an unsupported keyword. Only
        # prefer JSON after distinct schemas fail and their JSON retries work.
        # Retain schema as a fallback and allow explicit probes to re-negotiate.
        if (mode == 'auto' and not getattr(self, '_probing', False)
                and len(self._ambiguous_fallbacks.get(self._dialect_identity(), ())) >= 2):
            formats.reverse()
        retrying_ambiguous_schema = False
        if self.profile['allow_text'] and 'text' not in formats:
            formats.append('text')
        sink = getattr(self, 'trace_callback', None)
        service_retries = 0
        while formats:
            format_name = formats.pop(0)
            if (format_name, '*') in self._format_rejections or (format_name, signature) in self._format_rejections:
                continue
            if format_name == 'json_schema' and any(
                (format_name, feature) in self._format_rejections for feature in schema_features
            ):
                continue
            request = dict(payload)
            if self.profile['stream'] and not getattr(self, '_probing', False):
                request['stream'] = True
            request.pop('temperature', None)
            request.pop('max_tokens', None)
            request.pop('max_completion_tokens', None)
            if self.profile['send_temperature']:
                request['temperature'] = self.profile['temperature']
            if self.profile['token_limit_parameter']:
                request[self.profile['token_limit_parameter']] = self.profile['max_output_tokens']
            if format_name == 'text':
                request.pop('response_format', None)
            elif format_name == 'json_schema':
                request['response_format'] = {'type': 'json_schema', 'json_schema': {'name': 'unreal_output', 'schema': provider_schema}}
            else:
                request['response_format'] = {'type': 'json_object'}
            parameter = self.profile['reasoning_parameter']
            if parameter:
                request[parameter] = self.profile['reasoning_value']
            from ..context import ContextManager, ContextBudgetExceeded
            def lifecycle(event, data):
                callback = getattr(self, 'lifecycle', None)
                if not callback or getattr(self, '_probing', False):
                    return {}
                result = callback(event, redact(copy.deepcopy(data), (self.api_key,))) or {}
                if not isinstance(result, dict):
                    raise ProviderError('Lifecycle hook must return an object')
                if result.get('allow') is False:
                    raise ProviderError('Lifecycle hook denied request: ' + str(result.get('reason', 'denied')))
                return result

            # Extensions cannot overwrite the user task, requirements or tool contracts.
            request['messages'] = copy.deepcopy(request['messages'])
            if format_name != 'json_schema' and not getattr(self, '_probing', False):
                attach_contract(request['messages'], schema)

            def project_evidence(value, *, task, criteria):
                return compact_observations(recent_observations(value, limit=1), limit=1,
                                            targets=[task, json.dumps(criteria)])
            manager = ContextManager(project_observations=project_evidence,
                                     summarize_previous=summarize_previous_task)
            try:
                snapshot = manager.build(request, self.profile,
                    extensions=getattr(self, 'context_extensions', None),
                    context_build=lambda data: lifecycle('context_build', data),
                    before_compaction=lambda data: lifecycle('before_compaction', data),
                    after_compaction=lambda data: lifecycle('after_compaction', data),
                    disable_compaction=getattr(self, 'disable_compaction', False))
            except ContextBudgetExceeded as exc:
                if sink:
                    sink(exc.snapshot.metrics())
                raise PlanningFailure(str(exc), 'context_limit') from exc
            request, context, estimated = snapshot.request, snapshot.context, snapshot.estimated_tokens
            parts = snapshot.parts()
            input_value = {'messages': request['messages'], 'response_format': request.get('response_format')}
            if sink:
                sink(snapshot.metrics())
                if snapshot.before_tokens != estimated:
                    sink({'kind': 'context_compaction', 'reason': 'pre_request_budget',
                          'before_estimated_tokens': snapshot.before_tokens, 'after_estimated_tokens': estimated,
                          'window': snapshot.window, 'reserve': snapshot.reserve})
            lifecycle('before_llm_request', {'request': request, 'context_snapshot': snapshot.metrics()})
            reserved = self.ledger.reserve(self.model, self.profile, estimated)
            self.metrics['requests'] += 1
            self.metrics['input_characters'] += len(json.dumps(input_value, ensure_ascii=False))
            self.metrics['estimated_input_tokens'] += estimated
            if sink:
                sink(redact({'kind': 'model_request', 'payload': request, 'model': self.model,
                             'endpoint': self.endpoint, 'format': format_name, 'capabilities': self.server_capabilities,
                             'phase': context.get('phase', context.get('stage', 'routing')),
                             'selected_tools': [m.get('name') for m in context.get('catalog', []) if isinstance(m, dict)],
                             'context_parts_estimated_tokens': parts,
                             'estimated_input_tokens': estimated, 'token_count_method': 'UTF-8 bytes / 2 estimate',
                             'output_limit': self.profile['max_output_tokens'], 'profile': self.profile}, (self.api_key,)))
            try:
                response = self._request(request, headers)
                self.ledger.account(self.model, reserved, response.get('usage') if isinstance(response, dict) else None)
                lifecycle('after_llm_response', {'response': response, 'context_snapshot': snapshot.metrics()})
                if retrying_ambiguous_schema and format_name == 'json_object':
                    # Remember only this exact schema and only after the alternative worked.
                    self._format_rejections.add(('json_schema', signature))
                    self._ambiguous_fallbacks.setdefault(self._dialect_identity(), set()).add(signature)
                self._preferred_response_format = format_name
                self.server_capabilities[format_name] = 'accepted_unverified'
                if isinstance(response, dict):
                    choices = response.get('choices', [])
                    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                        message = choices[0].get('message', {})
                        if isinstance(message, dict) and any(message.get(k) is not None for k in ('reasoning_content', 'reasoning')):
                            self.server_capabilities['reasoning_fields'] = 'observed'
                    usage = response.get('usage')
                    if isinstance(usage, dict):
                        self.metrics['usage'].append(usage)
                    self.metrics['output_characters'] += len(json.dumps(response, ensure_ascii=False))
                if sink:
                    sink(redact({'kind': 'model_response', 'response': response}, (self.api_key,)))
                return response
            except HTTPError as exc:
                detail, code = exc.read().decode('utf-8', errors='replace'), exc.code
                exc.close()
                lower = detail.lower()
                grammar = any(word in lower for word in ('grammar', 'gbnf'))
                schema_error = any(word in lower for word in ('json schema', 'invalid schema', 'invalid_json_schema'))
                unsupported = schema_error or any(word in lower for word in ('response_format', 'response format', 'json_schema', 'json_object', 'structured output'))
                category = ('permissions' if code in (401, 403) else 'timeout' if code in (408, 504)
                            else 'grammar' if grammar else 'schema_compatibility' if schema_error else 'unsupported_format' if unsupported
                            else 'context_limit' if 'context' in lower and any(w in lower for w in ('exceed', 'length', 'token')) else 'http_api')
                if sink:
                    sink(redact({'kind': 'model_error', 'category': category, 'http_status': code, 'error': detail}, (self.api_key,)))
                if code == 503 and service_retries < 2:
                    delay = _service_retry_delay(exc.headers, service_retries)
                    deadline = getattr(self, "task_deadline", None)
                    if delay <= 60 and (deadline is None or time.monotonic() + delay < deadline):
                        service_retries += 1
                        if sink:
                            sink({"kind": "model_service_retry", "http_status": code,
                                  "attempt": service_retries, "delay": delay})
                        pause = getattr(self, "check_pause", None)
                        for _ in range(delay):
                            if pause:
                                pause()
                            time.sleep(1)
                        if pause:
                            pause()
                        formats.insert(0, format_name)
                        continue
                if (code == 400 and format_name == 'json_schema' and mode == 'auto'
                        and complex_schema
                        and category == 'http_api'
                        and ('json_object', '*') not in self._format_rejections
                        and ('json_object', signature) not in self._format_rejections
                        and _generic_invalid_request(detail)):
                    retrying_ambiguous_schema = True
                    self.metrics['fallbacks'] += 1
                    if sink:
                        sink({'kind': 'model_format_retry', 'http_status': code,
                              'from': 'json_schema', 'to': 'json_object'})
                    continue
                if code in (400, 422, 500) and (grammar or unsupported):
                    if getattr(self, '_probing', False) and format_name == 'json_schema':
                        self.server_capabilities['probe_error'] = 'HTTP {} · {}'.format(
                            code, redact(detail, (self.api_key,))[:600])
                    self._format_rejections.add((format_name, signature if grammar or schema_error else '*'))
                    if format_name == 'json_schema' and schema_error:
                        for feature in schema_rejection_features(detail,
                                optional_fields='object:optional_fields' in schema_features) & schema_features:
                            self._format_rejections.add((format_name, feature))
                        features = {entry for entry in self._format_rejections
                                    if entry[1].startswith(('keyword:', 'root:', 'object:'))}
                        if features:
                            self.DIALECT_REJECTION_CACHE[self._dialect_identity()] = dict(
                                at=time.monotonic(), rejections=features)
                            if len(self.DIALECT_REJECTION_CACHE) > 32:
                                self.DIALECT_REJECTION_CACHE.pop(next(iter(self.DIALECT_REJECTION_CACHE)))
                    self.FORMAT_REJECTION_CACHE[identity] = {'at': time.monotonic(), 'rejections': set(self._format_rejections)}
                    if len(self.FORMAT_REJECTION_CACHE) > 32:
                        self.FORMAT_REJECTION_CACHE.pop(next(iter(self.FORMAT_REJECTION_CACHE)))
                    self.server_capabilities[format_name] = 'grammar_rejected' if grammar else 'unsupported'
                    self.metrics['fallbacks'] += 1
                    continue
                error = ProviderError('LLM request failed: HTTP {}: {}'.format(code, redact(detail, (self.api_key,))))
                error.http_status = code
                error.category = category
                raise error from exc
            except (URLError, OSError, ValueError) as exc:
                error = ProviderError('LLM request failed: {}'.format(redact(str(exc), (self.api_key,))))
                error.category = 'response_shape' if isinstance(exc, json.JSONDecodeError) else 'timeout' if isinstance(exc, TimeoutError) or 'timed out' in str(exc).lower() else 'http_api'
                deadline = getattr(self, 'task_deadline', None)
                if error.category == 'timeout' and deadline is not None and time.monotonic() >= deadline:
                    error = ProviderError('Task time budget exhausted while waiting for the model response')
                    error.category = 'timeout'
                if sink:
                    sink({'kind': 'model_error', 'category': error.category, 'error': str(error)})
                raise error from exc
        error = ProviderError('No compatible structured response format; text fallback requires explicit allow_text=true')
        error.category = 'unsupported_format'
        raise error

    def probe_capabilities(self, *, headers=None, refresh=False):
        """Counterfactual constant probe: accepting HTTP alone proves nothing."""
        import uuid
        key = self._profile_identity()
        if self.profile['response_format'] in {'json_object', 'text'}:
            return copy.deepcopy(self.server_capabilities)
        if refresh or getattr(self, '_capability_identity', None) != key:
            self._restore_format_rejections(key)
        if refresh:
            self._ambiguous_fallbacks.pop(self._dialect_identity(), None)
            self._format_rejections = {entry for entry in self._format_rejections
                                       if entry[1].startswith(('keyword:', 'root:', 'object:'))}
            entry = self.FORMAT_REJECTION_CACHE.pop(key, None)
            if entry and self._format_rejections:
                self.FORMAT_REJECTION_CACHE[key] = dict(entry, rejections=set(self._format_rejections))
        cached = self.CAPABILITY_CACHE.get(key)
        if not refresh and cached and time.monotonic() - cached['at'] < 3600:
            self.server_capabilities.update(cached['capabilities'])
            if cached['capabilities'].get('schema_constraint_probe') is False:
                self._format_rejections.add(('json_schema', '*'))
            return copy.deepcopy(self.server_capabilities)
        if headers is None:
            _, headers = connection_settings(self.endpoint, self.api_key)
        nonce = uuid.uuid4().hex
        self.server_capabilities.pop('probe_error', None)
        schema = {'type': 'object', 'properties': {'probe': {'type': 'string', 'const': nonce}},
                  'required': ['probe'], 'additionalProperties': False}
        self._probing = True
        try:
            body = self._request_safe({'model': self.model, 'messages': [{'role': 'user', 'content': prompt("schema_probe")}]}, headers, output_schema=schema)
            try:
                passed = self._preferred_response_format == 'json_schema' and final_object(body) == {'probe': nonce}
            except ResponseError as exc:
                if exc.category in {'http_api', 'refusal'}:
                    error = ProviderError('Capability probe failed: ' + str(exc))
                    error.category = exc.category
                    raise error from exc
                passed = False
            self.server_capabilities['schema_constraint_probe'] = passed
            if not passed:
                self._format_rejections.add(('json_schema', '*'))
                self.server_capabilities['json_schema'] = 'constraint_probe_failed'
            key = self._profile_identity()
            self.CAPABILITY_CACHE[key] = {'at': time.monotonic(), 'capabilities': copy.deepcopy(self.server_capabilities)}
            if len(self.CAPABILITY_CACHE) > 32:
                self.CAPABILITY_CACHE.pop(next(iter(self.CAPABILITY_CACHE)))
            return copy.deepcopy(self.server_capabilities)
        finally:
            self._probing = False

    def plan_verification(self, task: str, context: Dict[str, Any]) -> Dict[str, Any]:
        """Return a read-only batch and declarative checks over its results."""
        verification_context = dict(context)
        verification_context["verification_only"] = True
        response = self(task, verification_context)
        if not isinstance(response, dict) or not isinstance(response.get("commands"), list):
            raise ProviderError("verification plan must contain commands")
        assertions = response.get("assertions")
        if not isinstance(assertions, list) or not assertions:
            raise ProviderError("verification plan must contain concrete assertions")
        from .contracts.action_contract import ACTION_METADATA
        actions = context.get("capabilities", {}).get("actions", [])
        for command in response["commands"]:
            action = command["action"]
            metadata = next((item for item in actions if isinstance(item, dict)
                             and item.get("name", item.get("action")) == action), None)
            mutates = (metadata.get("mutates", metadata.get("mutating")) if metadata else
                       ACTION_METADATA.get(action, {}).get("mutates", True))
            if is_mutating(command) or (mutates and action != 'backend.operation'):
                raise ProviderError("verification plan must use read-only actions: {}".format(action))
        plan = {key: value for key, value in response.items() if key != "assertions"}
        try:
            validate_document(plan)
        except ActionValidationError as exc:
            raise ProviderError(str(exc)) from exc
        for assertion in assertions:
            if (not isinstance(assertion, dict) or assertion.get("command_id") not in
                    {command["id"] for command in plan["commands"]} or
                    assertion.get("operator") not in {"equals", "not_equals", "exists"} or
                    not isinstance(assertion.get("path"), str) or not assertion["path"].startswith("$.")):
                raise ProviderError("verification assertion is malformed")
        plan["dry_run"] = False
        plan["assertions"] = assertions
        return plan


    @staticmethod
    def _parse_plan(body: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return final_object(body)
        except ResponseError as exc:
            error = ProviderError("LLM returned malformed output: " + str(exc))
            error.category = exc.category
            raise error from exc

    @staticmethod
    def validate_plan(plan: Dict[str, Any], catalog: list[str]) -> None:
        if not isinstance(plan, dict) or not isinstance(plan.get("commands"), list):
            raise ProviderError("LLM plan must be an object with commands")
        if len(plan["commands"]) > 200:
            raise ProviderError("LLM plan exceeds 200 commands")
        allowed, seen = set(catalog), set()
        for command in plan["commands"]:
            if not isinstance(command, dict) or not isinstance(command.get("id"), str) or not isinstance(command.get("action"), str):
                raise ProviderError("LLM plan contains an invalid command")
            if command["id"] in seen:
                raise ProviderError("LLM plan contains duplicate command ids")
            dependencies = command.get("depends_on", [])
            if not isinstance(dependencies, list) or any(dep not in seen for dep in dependencies):
                raise ProviderError("LLM plan contains an invalid dependency")
            if allowed and command["action"] not in allowed:
                raise ProviderError("LLM selected unsupported action: {}".format(command["action"]))
            seen.add(command["id"])

"""Action selection and capability projections from the native registry."""
import copy
import re
from .action_contract import ACTION_METADATA, ACTION_SCHEMAS, describe_contract, is_mutating, validate_document
from ...policy import read_catalog


def registry_check():
    errors = []
    for name, meta in ACTION_METADATA.items():
        if any(required not in ACTION_METADATA for required in meta.get('discovery', [])):
            errors.append(name + ': unknown discovery dependency')
        if any(ACTION_METADATA[required]['mutates'] for required in meta.get('discovery', []) if required in ACTION_METADATA):
            errors.append(name + ': discovery must be read-only')
        for probe in meta.get('verification_actions') or []:
            if probe not in ACTION_METADATA or (ACTION_METADATA[probe]['mutates'] and probe != 'gameplay.verify_startup'):
                errors.append(name + ': invalid verification action ' + probe)
        if meta['arguments_schema'] != ACTION_SCHEMAS[name]:
            errors.append(name + ': argument schema differs')
        if not meta.get('description') or not meta.get('usage'):
            errors.append(name + ': metadata incomplete')
        usage = meta.get('usage', {})
        if any(key not in usage for key in ('required_arguments', 'permissions', 'success', 'errors', 'limits', 'prerequisites', 'side_effects')):
            errors.append(name + ': usage contract incomplete')
        try:
            validate_document({'commands': [meta['example']]})
            for probe in meta.get('discovery_probes', []):
                command = dict(probe, id='discovery_probe')
                validate_document({'commands': [command]})
                if is_mutating(command):
                    errors.append(name + ': discovery probe must not mutate')
        except (ValueError, KeyError, TypeError) as exc:
            errors.append(name + ': example invalid: ' + str(exc))
    return errors


def capability_view(catalog, phase='action', read_only=False, selected=(), compact=False):
    registered = [m['name'] for m in describe_contract()]
    permitted = read_catalog(catalog) if read_only or phase in {'research', 'reconcile'} else catalog
    result = {'registered': registered, 'runtime_available': [m['name'] for m in catalog],
            'policy_allowed': [m['name'] for m in permitted], 'selected': sorted(selected),
            'phase': phase, 'read_only': read_only,
            'notice': 'Selection is a context subset, not backend support. Research/reconcile restrict execution temporarily. Obtain contracts from the runtime catalog; unsupported requires an actual capability limitation.'}
    if compact:
        result['registered_count'] = len(result.pop('registered'))
        result.pop('notice')
    return result


def preferred_actions(catalog, task):
    """Find direct operations for a requested outcome within the supplied catalog.

    This only selects contracts. Argument generation, prerequisites and write
    permission remain the responsibility of the regular planning/execution path.
    """
    available = {m['name'] for m in catalog}
    text = task.casefold()
    explicit = [name for name in sorted(available) if name in text]
    # Explicit native names outrank inferred alternatives. A named backend or
    # reflection call is also intentional, so leave that selection intact.
    if explicit:
        return explicit
    creates = re.search(r'\b(?:creat\w*|build\w*|construct\w*|spawn\w*|place\w*|add\w*|'
                        r'созда\w*|постро\w*|размест\w*|расстав\w*|добав\w*|собер\w*)\b', text)
    candidates = []
    if creates:
        geometry = re.search(r'\b(?:cubes?|spheres?|cylinders?|cones?|planes?|primitives?|'
                             r'roads?|tracks?|guardrails?|barriers?|platforms?|columns?|stairs?|'
                             r'куб\w*|сфер\w*|цилиндр\w*|конус\w*|плоскост\w*|примитив\w*|'
                             r'трасс\w*|дорож\w*|огражден\w*|барьер\w*|платформ\w*|колонн\w*|лестниц\w*)\b', text)
        # A specific mesh/Blueprint or spline describes its own construction
        # mechanism. Do not silently substitute primitive geometry for it.
        specified_asset = re.search(r'\b(?:blueprint|spline|landscape|skeletal|static\s*mesh|'
                                    r'сплайн\w*|ландшафт\w*|блюпринт\w*)\b', text)
        if geometry and not specified_asset:
            candidates.append('level.create_primitive')
        if re.search(r'\b(?:folders?|directories|папк\w*|каталог\w*)\b', text):
            candidates.append('content.create_folder')
        if re.search(r'\b(?:materials?|материал\w*)\b', text) and not geometry:
            candidates.append('material.create')
    return [name for name in candidates if name in available]


# Operations normally used together after reading the same target. Treat the
# group as a routing preference, never as an executable recipe.
AUTHORING_GROUPS = {
    'blueprint.graph.inspect': ('blueprint.graph.add_node', 'blueprint.graph.connect',
                                'blueprint.graph.set_pin_value'),
}


def authoring_contracts(catalog, reads, plan=None):
    """Resolve edits from actual inspection contracts, even for behavioral criteria.

    A Play predicate may never mention the asset or graph used to implement it.
    Look for operations that both consume and verify against the observed data.
    Return names only. The runtime catalog and milestone still bound the choice.
    """
    available = {m['name']: m for m in catalog}
    allowed = set(available)
    if plan:
        active = next((item for item in plan['items'] if item['status'] != 'verified'), None)
        allowed = set(active['writes']) if active else set()
    result = []
    for read in dict.fromkeys(reads):
        if read not in available:
            continue
        matching = [m for m in catalog if m['mutates'] and m['name'] in allowed
                    and read in (m.get('discovery') or []) and read in (m.get('verification_actions') or [])]
        # Node creation and pin wiring form one editing operation across steps.
        # Keep their schemas together even when the acceptance test is in Play.
        priority = AUTHORING_GROUPS.get(read, ())
        matching.sort(key=lambda m: (m.get('workflow') != available[read].get('workflow'),
                                     priority.index(m['name']) if m['name'] in priority else len(priority),
                                     m['name']))
        result.extend(m['name'] for m in matching[:3])
    return list(dict.fromkeys(result))


def resolve_selection(catalog, selected, *, task='', criteria=(), known=(), requested=(), read_only=False, limit=6):
    """Expand a router subset from canonical metadata; never grant permissions."""
    by_name = {m['name']: m for m in catalog}
    preferred = preferred_actions(read_catalog(catalog) if read_only else catalog, task)
    direct_dependencies = [name for action in preferred for name in ACTION_METADATA.get(action, {}).get('discovery', [])
                           if name in by_name]
    chosen = list(preferred) + direct_dependencies + [name for name in known if name in by_name]
    roots = [ACTION_METADATA[name] for name in sorted(set(selected) | set(known) | set(preferred)) if name in ACTION_METADATA]
    # Resolve prerequisites BEFORE filtering by phase: selected mutations may be
    # temporarily absent from catalog but their permitted inspections must remain.
    dependencies = []
    for index in range(max((len(m.get('discovery', [])) for m in roots), default=0)):
        for meta in roots:
            if len(meta.get('discovery', [])) > index:
                name = meta['discovery'][index]
                if name in by_name and name not in dependencies:
                    dependencies.append(name)
    if read_only:
        chosen = dependencies + chosen
    required = [c.get('command', {}).get('action') for c in criteria]
    chosen.extend(name for name in required if name in by_name and name not in chosen)
    chosen.extend(name for name in sorted(selected) if name in by_name and name not in chosen)
    if not read_only:
        chosen.extend(name for name in dependencies if name not in chosen)
    terms = set(re.findall(r'[^\W_]+', task.casefold()))
    def rank(meta):
        words = set(re.findall(r'[^\W_]+', (meta['name'] + ' ' + meta['description']).casefold()))
        return (-len(terms & words), meta['name'])
    ranked = sorted(catalog, key=rank)
    # Empty/incomplete routing is not proof of unsupported. Keep a path to
    # permitted mutation even when the router chose only inspection tools.
    if not read_only and not any(by_name[n]['mutates'] for n in chosen):
        candidate = next((m for m in ranked if m['mutates']), None)
        if candidate:
            chosen.insert(0, candidate['name'])
    if not chosen:
        chosen = [m['name'] for m in ranked[:limit]]
    ordered = [by_name[name] for name in dict.fromkeys(chosen)]
    if not read_only and limit >= 3:
        # A mutation window must retain the contracts needed to inspect its
        # target. Otherwise a cached router choice can permanently exclude the
        # very reads needed to finish or repair the selected operation.
        writes = [m for m in ordered if m['mutates']]
        required_names = list(dict.fromkeys(required))
        required = set(required_names)
        def dependency_rank(meta):
            discovered = ACTION_METADATA.get(meta['name'], {}).get('discovery', [])
            return (meta['name'] not in preferred, -len(required.intersection(discovered)),
                    -meta['name'].count('.'), -len(discovered), chosen.index(meta['name']))
        primary = min(writes, key=dependency_rank) if writes else None
        if primary:
            deps = ACTION_METADATA.get(primary['name'], {}).get('discovery', [])
            namespaces = primary['name'].split('.')[:-1]
            prefixes = ['.'.join(namespaces) + '.', namespaces[-1] + '.']
            deps = sorted((n for n in deps if n in by_name),
                          key=lambda n: (not any(n.startswith(p) for p in prefixes),
                                         n not in required, deps.index(n)))
            requested_reads = [n for n in (*preferred, *known) if n in by_name and not by_name[n]['mutates']]
            reads = list(dict.fromkeys(requested_reads[:1] + [
                n for n in required_names if n in by_name and not by_name[n]['mutates']] + deps))
            # Keep two authoring choices when possible. Dependencies occupy the
            # remaining slots, and incidental router choices can be recalled.
            if reads:
                reads = reads[:max(1, limit - min(2, len(writes)))]
                remaining = [m for m in writes if m is not primary]
                if any(c.get('command', {}).get('action') == 'blueprint.graph.inspect'
                       and c.get('path') == 'connections' and c.get('operator') == 'contains' for c in criteria):
                    remaining.sort(key=lambda m: (m['name'] not in preferred, m['name'] not in known,
                                                  m['name'] != 'blueprint.graph.connect'))
                roots = [primary] + remaining[:1]
                promoted = roots + [by_name[n] for n in reads]
                promoted_names = {m['name'] for m in promoted}
                ordered = promoted + [m for m in ordered if m['name'] not in promoted_names]
    # Explicit, current help has priority over inferred tools and historical
    # contracts. Load the live schemas, never schemas from the help response.
    pinned = [name for name in dict.fromkeys(requested) if name in by_name
              and (not read_only or not by_name[name]['mutates'])]
    if pinned:
        dependencies = list(dict.fromkeys(name for root in pinned
                            for name in ACTION_METADATA.get(root, {}).get('discovery', [])
                            if name in by_name and name not in pinned and not by_name[name]['mutates']))
        workflows = {by_name[name].get('workflow') for name in pinned}
        dependencies.sort(key=lambda name: by_name[name].get('workflow') not in workflows)
        promoted = pinned + dependencies
        ordered = [by_name[name] for name in promoted] + [m for m in ordered if m['name'] not in promoted]
    bounded = ordered[:limit]
    if not read_only and not any(m['mutates'] for m in bounded):
        write = next((m for m in ordered if m['mutates'] and m['name'] in selected),
                     next((m for m in ordered if m['mutates']), None))
        if write and len(pinned) < limit:
            bounded = bounded[:len(pinned)] + [write] + bounded[len(pinned):limit - 1]
    return bounded

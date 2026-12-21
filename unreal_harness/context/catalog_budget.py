"""Bound visible action contracts by input budget and actual schema cost."""
from . import context_limits
from ..diagnostics.observability import estimate_tokens


class CatalogBudgetError(ValueError):
    """The active operation cannot fit without dropping required contracts."""


def catalog_cost(meta):
    """Include both the contextual contract and its command schema on the wire."""
    compact = {key: (value[:120] if key == 'description' else value)
               for key, value in meta.items() if key in {'name', 'description', 'arguments_schema'}}
    return estimate_tokens(compact) + estimate_tokens(meta.get('arguments_schema', {})) + 96


def _budget(profile, context):
    window, reserve = context_limits(profile)
    # Account for evidence and fixed state without counting the full routing
    # catalog, which is not sent as contextual action schemas.
    excluded = {'action_catalog', 'catalog', 'known_help', 'learned_contracts'}
    state = {key: value for key, value in (context or {}).items() if key not in excluded}
    available = window - reserve - estimate_tokens(state) - 3072
    # A single structured operation may need several companion contracts.
    # Keep room for their schemas even on a 16k server, subject to live state.
    return max(0, min(24000, window * 2 // 5, available))


def _limit(explicit_limit):
    if explicit_limit is not None and (type(explicit_limit) is not int or explicit_limit < 1):
        raise ValueError('Explicit catalog limit must be a positive integer or null')
    return explicit_limit


def catalog_limit(catalog, profile, context=None, *, explicit_limit=None):
    """Estimate a routing count. Final packing uses the selected contracts."""
    limit = _limit(explicit_limit)
    if not catalog:
        return 0
    budget = _budget(profile, context)
    # A typical schema allows routing to assemble an operation's dependencies.
    # Final selection measures each concrete schema rather than this estimate.
    costs = sorted(catalog_cost(meta) for meta in catalog)
    typical = costs[len(costs) // 2]
    count = min(len(catalog), max(1, budget // typical))
    return min(count, limit) if limit is not None else count


def select_catalog(catalog, preferred_names, profile, context=None, pinned=(), explicit_limit=None):
    """Pack prioritized runtime contracts without silently losing required tools.

    The caller supplies dependency closure in pinned. Unavailable names never
    introduce a contract from a different runtime or bypass permissions.
    """
    limit = _limit(explicit_limit)
    available = {meta['name']: meta for meta in catalog}
    required = list(dict.fromkeys(name for name in pinned if name in available))
    budget = _budget(profile, context)
    required_cost = sum(catalog_cost(available[name]) for name in required)
    if required_cost > budget or limit is not None and len(required) > limit:
        raise CatalogBudgetError('Required action contracts exceed the catalog budget. '
                                 f'Actions={required}, estimated_tokens={required_cost}, '
                                 f'budget={budget}, explicit_limit={limit}')
    names = list(dict.fromkeys([*required, *preferred_names, *available]))
    selected, used = [], 0
    for name in names:
        meta = available.get(name)
        if meta is None:
            continue
        if limit is not None and len(selected) >= limit:
            break
        cost = catalog_cost(meta)
        # Preserve one active contract so final request compaction can reclaim
        # history space. The request-wide context check remains authoritative.
        if used + cost <= budget or not selected:
            selected.append(meta)
            used += cost
    return selected

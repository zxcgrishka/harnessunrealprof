"""Derive durable authoring contract requirements without granting execution rights."""
from ...unreal.contracts.catalog import AUTHORING_GROUPS, authoring_contracts
from ...security import signature


def _targets(value):
    result = set()
    if isinstance(value, str) and value.startswith('/Game/'):
        result.add(value.split(':', 1)[0].split('.', 1)[0])
    elif isinstance(value, dict):
        for item in value.values():
            result.update(_targets(item))
    elif isinstance(value, list):
        for item in value:
            result.update(_targets(item))
    return result


def tool_requirements(catalog, criteria, objective=None, history=(), plan=None,
                      previous=None, read_only=False):
    """Keep the active object's implementation tools through behavior verification.

    Successful observations are routing evidence only. Runtime capabilities and
    the real active milestone restrict every returned mutator. Historical tools
    for another object cannot become an authority or evidence of completion.
    """
    objective = objective or {}
    previous = previous or {}
    by_name = {m['name']: m for m in catalog}
    ids = set(objective.get('checks', []))
    relevant = [c for c in criteria if not ids or c.get('id') in ids]
    behavior = objective.get('intent') == 'implement_behavior' or any(
        c.get('command', {}).get('action') == 'gameplay.verify_startup' for c in relevant)
    targets = _targets(objective.get('implementation_targets', []))
    targets.update(_targets([c.get('command', {}).get('arguments', {}) for c in relevant]))
    # Behavioral predicates often use roles (game_mode, pawn) instead of asset
    # paths. The fixed acceptance set supplies the object identities in that case.
    if behavior:
        targets.update(_targets([c.get('command', {}).get('arguments', {}) for c in criteria]))
    active = next((i for i in (plan or {}).get('items', []) if i['status'] != 'verified'), None)
    allowed = set(active['writes']) if active else set(by_name) if plan is None else set()
    permitted = {name for name, m in by_name.items()
                 if not m.get('mutates', m.get('mutating', False)) or not read_only and name in allowed}
    reads, performed = [], []
    for entry in history:
        document, result = entry.get('document', {}), entry.get('result', {})
        if (not isinstance(result, dict) or document.get('dry_run') or result.get('dry_run')
                or 'preflight' in entry.get('phase', '')):
            continue
        replies = {r.get('id'): r for r in result.get('commands', []) if isinstance(r, dict)}
        for command in document.get('commands', []):
            name = command.get('action')
            reply = replies.get(command.get('id'), {})
            if name not in permitted or reply.get('success') is not True or reply.get('skipped'):
                continue
            addressed = _targets(command.get('arguments', {}))
            if targets and not targets.intersection(addressed):
                continue
            if not addressed:
                continue
            if by_name[name].get('mutates', False):
                performed.append(name)
                # Companion tools remain necessary after a successful write.
                reads.extend(by_name[name].get('verification_actions') or [])
            else:
                reads.append(name)
    for criterion in relevant:
        name = criterion.get('command', {}).get('action')
        # A broad world listing alone cannot distinguish creation, movement,
        # property editing, etc. Leave this choice to the goal router.
        if (targets or name in AUTHORING_GROUPS) and name in permitted and not by_name[name].get('mutates', False):
            reads.append(name)
    # Concrete graph implementation outranks generic reflection, save and world
    # setup after that graph has been observed. Preserve within-workflow order.
    reads = list(dict.fromkeys(reads))
    reads.sort(key=lambda name: (name not in AUTHORING_GROUPS, -name.count('.')))
    edits = authoring_contracts([m for m in catalog if m['name'] in permitted], reads, plan)
    same = previous.get('objective_key') == signature([sorted(ids), sorted(targets)])
    overlapping = bool(targets.intersection(previous.get('targets', [])))
    retained = previous.get('required', []) if same or behavior and overlapping else []
    # Keep a complete operation usable in narrow windows before filling
    # remaining slots with unrelated editing options.
    primary = next((name for name in reads if name in AUTHORING_GROUPS), None)
    companion = []
    if primary:
        group = [name for name in AUTHORING_GROUPS[primary] if name in edits]
        companion = [*group, primary, *(dep for name in group for dep in by_name[name].get('discovery', [])
                                     if dep in permitted and not by_name[dep].get('mutates'))]
    candidates = [*companion, *edits, *performed, *retained, *reads]
    required = list(dict.fromkeys(n for n in candidates if n in permitted))
    # Schemas for prerequisites travel with their writes. A resolver may choose
    # how to serialize these, but must budget the entire operation together.
    for name in list(required):
        for dependency in [*(by_name[name].get('discovery') or []),
                           *(by_name[name].get('verification_actions') or [])]:
            if dependency in permitted and dependency not in required:
                required.append(dependency)
    return dict(objective_key=signature([sorted(ids), sorted(targets)]), required=required,
                workflows=list(dict.fromkeys(by_name[n].get('workflow') for n in required
                                             if by_name[n].get('workflow'))),
                targets=sorted(targets),
                notice='Required contracts guide selection only. They do not prove implementation or authorize writes.')

"""Compute the authoritative editor tool set from host and live capabilities."""
from ..unreal.contracts.compatibility import runtime_catalog
from ..unreal.guidance import enrich_catalog
from ..policy import read_catalog
from ..planning.plan_scope import permits_builtin_geometry


def native_catalog(agent, task, capabilities, actions, read_only):
    catalog, schemas = runtime_catalog(capabilities, actions, lambda: agent._submit(
        {"commands": [{"id": "describe", "action": "system.describe_actions", "arguments": {}}]}, "capabilities"))
    catalog = enrich_catalog(catalog, task)
    excluded = {'level.delete_actor'}
    from ..policy import forbids_play
    if forbids_play(agent.prompt_plan['task'] if agent.prompt_plan else task) or forbids_play(task):
        excluded.add('gameplay.verify_startup')
    if not permits_builtin_geometry(agent.prompt_plan['task'] if agent.prompt_plan else task):
        excluded.add('level.create_primitive')
    catalog = [meta for meta in catalog if meta['name'] not in excluded]
    if capabilities.get("graph_bridge_available") is False:
        catalog = [meta for meta in catalog if not meta["name"].startswith(("graph.", "blueprint.graph."))]
    if read_only:
        play_tools = [meta for meta in catalog if agent.play_only and meta["name"] == "gameplay.verify_startup"]
        catalog = read_catalog(catalog) + play_tools
    return catalog, schemas

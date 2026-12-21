"""Local onboarding and contract-backed tool help for provider-neutral agents."""
import copy
import re

from .action_contract import check, validate_document, WORKFLOWS


GUIDE_VERSION = "2"
GUIDE = (
    "You operate Unreal through a host-controlled JSON harness. Workflow: inspect -> define fixed checks -> "
    "act in small batches -> read back -> finish for host verification. The host validates and preflights commands; "
    "you cannot execute arbitrary code. Successful creation is not proof that the whole task passed. "
    "Unknown execution requires recovery, never retry. On known partial failure preserve successful changes and inspect before repair. "
    "Schemas supplied in catalog are already usable tools. status:help asks for DOCUMENTATION only, never for Unreal results. To obtain project data or discover types/properties, call the read tool with status:act. Use help only for missing contracts. "
    "Separate world/level actors from reusable Content Browser assets; choose the workflow matching the requested outcome. Do not create a package merely to place existing content. "
    "A class creates its default instance, not invented meshes or components. Visible geometry needs an actual source asset/component configuration and read-back of that source, not only an actor label. "
    "Do not guess properties, node types or pins; criteria preparation has its own schema. Examples are hypothetical, not project observations. "
    "Use fresh observations for paths and identities; persistent memory is historical. Save only as requested."
)

from .action_contract import PURPOSES as DESCRIPTIONS



def selection_requested(task):
    return any(term in task.casefold() for term in ("selected", "selection", "выделен", "выбран"))


def enrich_catalog(catalog, task=None):
    result = copy.deepcopy(catalog)
    for meta in result:
        meta["description"] = meta.get("description") or DESCRIPTIONS.get(meta["name"], meta["name"].replace(".", " "))
        if meta["name"] == "level.inspect":
            arguments = meta["arguments_schema"]["properties"]
            if "query" in arguments:
                arguments["query"]["description"] = "Literal case-insensitive substring of actor name/label, not a filter expression."
            if "selected_only" in arguments:
                arguments["selected_only"]["description"] = "Restrict to editor selection only when explicitly requested by the user."
                if task is not None and not selection_requested(task):
                    arguments["selected_only"]["const"] = False
    return result


def tool_directory(catalog):
    directory = {}
    for meta in catalog:
        directory.setdefault(meta["name"].split(".")[0], []).append(meta["name"])
    return directory


def workflow_guidance(catalog):
    names = {m.get('workflow') for m in catalog}
    return {name: copy.deepcopy(WORKFLOWS[name]) for name in sorted(names - {None}) if name in WORKFLOWS}


def resolve_known_help(step, catalog, known, phase, record=None):
    """A repeated request for a parameterless read can fetch data, not more docs."""
    if not isinstance(step, dict) or step.get('status') != 'help' or step.get('commands') != []:
        return step
    query = ' '.join(str(step.get('help_query', '')).strip().casefold().split())
    if query not in known:
        return step
    meta = next((m for m in catalog if m['name'] == query), None)
    if meta and not meta['mutates'] and not query.startswith('system.'):
        command = {'id': 'read_known_tool', 'action': query, 'arguments': {}}
        try:
            validate_document({'commands': [command]})
        except ValueError:
            pass
        else:
            if record:
                record({'kind': 'model_normalization', 'known_help_to_read': query,
                        'reason': 'Contract already provided; fetch actual data with a validated parameterless read'})
            return {'status': 'act', 'reason': 'Fetch actual data using the already known read contract', 'commands': [command]}
    if isinstance(known.get(query), dict) and known[query].get('unavailable'):
        raise ValueError("Action '" + query + "' is unavailable in this runtime/policy. Contract already provided; do not request help for it again. Choose an available tool from catalog or tool_directory, or return status:'unsupported' if the task cannot be fulfilled.")
    raise ValueError('Contract already provided. help returns documentation, not execution results. Call a permitted tool with act and valid arguments; do not request this contract again. No mutation or example arguments were inferred.')


def tool_help(catalog, query, phase="action"):
    if not isinstance(query, str) or not query.strip() or len(query) > 200:
        raise ValueError("help_query must contain 1-200 characters")
    catalog = enrich_catalog(catalog)
    if query.strip() in {"workflow", "memory", "errors"}:
        topic = query.strip()
        if topic == "workflow":
            return {"topic": topic, "guide": GUIDE, "phase": phase}
        if topic == "memory":
            return {"topic": topic, "notice": "Historical evidence only. Recall is available in action phase when project memory is present.",
                    "example": {"status": "recall", "reason": "Find prior observations", "memory_query": "target asset path", "commands": []},
                    "archive": "Set memory_archive:true; search returns task_id and seq. Read with task ID in memory_query and memory_event_seq; optional memory_field selects a dot path. Continue large values with memory_offset=next_offset until null. Never replay archived commands.",
                    "hypothetical": True}
        return {"topic": topic, "hypothetical": True,
                "example_feedback": {"success": False, "commands": [{"id": "created", "success": True}, {"id": "edit", "success": False, "error": "Unknown property"}]},
                "next": "Keep the created object. Inspect it and discover actual reflected properties; repair only the failed edit. Do not repeat creation or weaken criteria. If execution is unknown, recover results before any retry."}
    exact = next((meta for meta in catalog if meta["name"] == query.strip()), None)
    if exact:
        result = {"name": exact["name"], "description": exact["description"], "mutates": exact["mutates"],
                  "allowed_in_phase": phase == "action" or (not exact["mutates"] and not exact["name"].startswith("system.")),
                  "arguments_schema": exact["arguments_schema"], "example": exact.get("example"),
                  "usage": exact.get('usage', {}),
                  "result_schema": exact.get('result_schema', {}),
                  "notice": "Example values are hypothetical; inspect actual targets before using them."}
        # Verify examples against the same canonical contract used for execution.
        if result["example"]:
            validate_document({"commands": [result["example"]]})
        return result
    if re.fullmatch(r"[a-z_]+(?:\.[a-z_]+)+", query.strip()) and not any(m["name"].startswith(query.strip() + ".") for m in catalog):
        return {"unavailable": query.strip(), "matches": [], "directory": tool_directory(catalog),
                "next": "Choose an available action from the directory; do not invent unavailable tools."}
    # A list of tool identifiers is a contract request, not a bag of words.
    # Preserve order and distinguish absent capabilities from similar names.
    identifiers = list(dict.fromkeys(re.split(r'[,;\s]+', query.strip().casefold())))
    if identifiers and all(re.fullmatch(r'[a-z_]+(?:\.[a-z_]+)+', name) for name in identifiers):
        by_name = {m['name']: m for m in catalog}
        return {'requested_actions': identifiers,
                'matches': [{key: by_name[name][key] for key in ('name', 'description', 'mutates')}
                            for name in identifiers if name in by_name],
                'unavailable_actions': [name for name in identifiers if name not in by_name],
                'next': 'Use the requested contracts in the current catalog. Only listed actions are executable.'}
    terms = re.findall(r"[^\W_]+", query.casefold())
    ranked = sorted(catalog, key=lambda m: (-sum(term in (m["name"] + " " + m["description"]).casefold() for term in terms), m["name"]))
    matches = [m for m in ranked if any(term in (m["name"] + " " + m["description"]).casefold() for term in terms)]
    return {"matches": [{"name": m["name"], "description": m["description"], "mutates": m["mutates"]} for m in matches[:6]],
            "next": "Request help_query with one exact action name for its authoritative schema and example.",
            "directory": tool_directory(catalog) if not matches else {}}


def examples_for(task, catalog, phase, feedback=None):
    """One relevant example, filtered by actual runtime capability and phase."""
    schemas = {meta["name"]: meta["arguments_schema"] for meta in catalog}
    text = task.casefold()
    repair = feedback and (feedback.get("success") is False or feedback.get("failed_criteria"))
    if repair or phase != "action":
        action = "level.inspect" if any(t in text for t in ("actor", "актор", "уров", "сцен")) else "content.list"
    elif any(t in text for t in ("material", "материал", "металлик")):
        action = "material.create"
    elif any(t in text for t in ("folder", "папк")):
        action = "content.create_folder"
    elif any(t in text for t in ('actor', 'актор')):
        action = 'level.spawn_actor'
    else:
        return []
    arguments = {"content.list": {"path": "/Game"}, "level.inspect": {"limit": 10},
                 "content.create_folder": {"path": "/Game/Examples/NewFolder"},
                 "material.create": {"folder": "/Game/Examples", "name": "M_Blue", "base_color": [0, 0, 1, 1], "metallic": 1, "roughness": 0.25}}
    if action == 'level.spawn_actor':
        arguments[action] = {'class': '/Script/Engine.Actor', 'actor_label': 'ExampleActor'}
    if action not in schemas:
        return []
    command = {"id": "example_step", "action": action, "arguments": arguments[action]}
    try:
        check(command['arguments'], schemas[action], action, allow_refs=False)
    except ValueError:
        return []
    validate_document({"commands": [command]})
    return [{"hypothetical": True, "when": "After a known failure: inspect before repair, preserving successful changes" if repair else "After fresh inspection confirms the requested destination is appropriate" if phase == "action" else "Initial read-only inspection",
             "step": {"status": "act", "reason": "Perform one focused step", "commands": [command]},
             "feedback": {"success": True, "commands": [{"id": "example_step", "success": True}]},
             "then": "Read back the requested values and satisfy fixed criteria before finish; success alone is insufficient."}]


def execution_feedback(history, last_execution):
    latest = next((entry for entry in reversed(history) if entry.get("phase") not in {"memory", "tool_help", "recovery"}), {})
    if latest.get("phase") == "acceptance":
        return {"phase": "acceptance", "failed_criteria": [c["id"] for c in latest.get("checks", []) if not c.get("success")],
                "next": "Keep all original criteria; inspect the failed outcomes and repair them."}
    result = latest.get("result") if isinstance(latest.get("result"), dict) else last_execution
    if not result:
        return None
    return {"phase": latest.get("phase"), "success": result.get("success"),
            'changed_objects': result.get('changed_objects', []),
            "commands": [{"id": c["id"], "success": c.get("success"), "skipped": bool(c.get("skipped")),
                          "error": str(c.get("error", ""))[:240]} for c in result.get("commands", [])[:4]],
            "next": "Inspect actual state before repairing failures; preserve completed changes." if not result.get("success") else "Continue toward fixed acceptance checks."}

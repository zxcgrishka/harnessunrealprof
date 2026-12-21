"""Shared, dependency-free action contract, installed alongside the UE executor.

Schemas describe transport values. Reflected property compatibility and native
asset availability still require Unreal. No schema can execute supplied code.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from itertools import product

CONTRACT_VERSION = "1.0"
MAX_COMMANDS = 200


class ActionValidationError(ValueError):
    def __init__(self, message: str, code: str = "validation_error"):
        super().__init__(message)
        self.code = code


def obj(properties=None, required=(), **extra):
    return dict(type="object", properties=properties or {}, required=list(required),
                additionalProperties=False, **extra)


def arr(items, minimum=0, maximum=2000):
    return dict(type="array", items=items, minItems=minimum, maxItems=maximum)


STR = {"type": "string", "minLength": 1}
BOOL = {"type": "boolean"}
NUM = {"type": "number"}
MAP = {"type": "object"}
ANY = {}
PATH = dict(STR, pattern=r"^/")
READ_ASSET = dict(STR, pattern=r"^/(?:Game|Engine)(?:/|$)")
GAME = dict(STR, pattern=r"^/Game(?:/|$)")
NAME = dict(STR, pattern=r"^[A-Za-z][A-Za-z0-9_]*$")
MODE = {"type": "string", "enum": ["fail", "reuse", "update"]}
VECTOR = arr(NUM, 3, 3)
COLOR = arr(NUM, 4, 4)
UNIT = dict(NUM, minimum=0, maximum=1)
LIMIT = {"type": "integer", "minimum": 1, "maximum": 2000}
OFFSET = {"type": "integer", "minimum": 0, "maximum": 1000000}
CONDITION_SCHEMA = {'oneOf': [obj({'ref': STR}, ['ref']),
                            *[obj({'ref': STR, field: schema}, ['ref', field])
                              for field, schema in [('equals', ANY), ('not_equals', ANY), ('exists', BOOL)]]]}
TRANSFORM = obj({"location": VECTOR, "rotation": VECTOR, "scale": VECTOR})
ENDPOINT = obj({"node": STR, "pin": STR}, ["node", "pin"])
CONFLICT = {"conflict_mode": MODE}
CREATE = {"folder": GAME, "name": NAME, "replace_existing": {"const": False}, **CONFLICT}
BLUEPRINT = {"blueprint": GAME}
GRAPH = {**BLUEPRINT, "graph": STR}
ACTOR = {"actor_name": STR, "actor_label": STR}
ACTOR_CHOICE = [{"required": ["actor_name"]}, {"required": ["actor_label"]}]
PRIMITIVE_ASSETS = {name.casefold(): '/Engine/BasicShapes/' + name + '.' + name
                    for name in ('Cube', 'Sphere', 'Cylinder', 'Cone', 'Plane')}

OPERATION_SCHEMAS = {
    "reparent_component": obj({"operation": {"const": "reparent_component"}, "component_name": STR,
                               "attach_to": STR}, ["operation", "component_name", "attach_to"]),
    "add_component": obj({"operation": {"const": "add_component"}, "component_type": PATH,
                          "component_name": NAME, "attach_to": STR, **CONFLICT},
                         ["operation", "component_type", "component_name"]),
    "add_variable": obj({"operation": {"const": "add_variable"}, "name": NAME,
                         "variable_type": {"enum": ["bool", "byte", "int", "int64", "float", "double", "string", "name", "text", "vector"]},
                         "container": {"enum": ["scalar", "array"]}, "instance_editable": BOOL,
                         **CONFLICT}, ["operation", "name", "variable_type"]),
    "set_component_property": obj({"operation": {"const": "set_component_property"}, "component_name": STR,
                                   "property": STR, "value": ANY, **CONFLICT},
                                  ["operation", "component_name", "property", "value"]),
    "set_collision_profile": obj({"operation": {"const": "set_collision_profile"}, "component_name": STR,
                                  "profile": dict(STR, maxLength=1023), **CONFLICT},
                                 ["operation", "component_name", "profile"]),
    "set_component_material": obj({"operation": {"const": "set_component_material"}, "component_name": STR,
                                   "slot": {"type": "integer", "minimum": 0}, "material": PATH, **CONFLICT},
                                  ["operation", "component_name", "material"]),
    "set_component_transform": obj({"operation": {"const": "set_component_transform"}, "component_name": STR,
                                    **TRANSFORM["properties"], **CONFLICT}, ["operation", "component_name"]),
    "set_class_property": obj({"operation": {"const": "set_class_property"}, "property": STR, "value": ANY,
                               **CONFLICT}, ["operation", "property", "value"]),
}
NODE_SCHEMAS = {}
for kind in ("function_call", "event", "operator", "custom_event", "branch", "sequence", "reroute", "self",
             "variable_get", "variable_set", "dynamic_cast", "struct_make", "struct_break"):
    fields = {"kind": {"const": kind}}
    required = ["kind"]
    if kind in ("function_call", "event", "operator"):
        fields.update(owner_class=PATH, function=STR); required += ["owner_class", "function"]
    elif kind == "custom_event":
        fields["event_name"] = NAME; required += ["event_name"]
    elif kind in ("variable_get", "variable_set"):
        fields["variable_name"] = STR; required += ["variable_name"]
    elif kind == "dynamic_cast":
        fields["target_class"] = PATH; required += ["target_class"]
    elif kind in ("struct_make", "struct_break"):
        fields["struct_path"] = PATH; required += ["struct_path"]
    NODE_SCHEMAS[kind] = obj(fields, required)
NODE_SCHEMAS['enhanced_input_action'] = obj(
    {'kind': {'const': 'enhanced_input_action'}, 'action': GAME}, ['kind', 'action'])

ACTION_SCHEMAS = {}
ACTION_METADATA = {}


def action(name, properties=None, required=(), mutates=False, description="", example=None, **extra):
    # conflict_mode is also injected by the existing declarative recipe expander.
    schema = obj({**(properties or {}), **CONFLICT}, required, **extra)
    ACTION_SCHEMAS[name] = schema
    ACTION_METADATA[name] = {"name": name, "mutates": mutates, "mutating": mutates,
                             "description": description, "arguments_schema": schema,
                             "example": {"id": name.replace(".", "_"), "action": name,
                                         "arguments": example or {}}}


action("system.capabilities")
action("system.describe_actions", description="Discover action argument schemas and mutation flags.")
action("object.describe", {"object": PATH, "limit": LIMIT, "offset": OFFSET, "query": STR}, ["object"])
action("object.describe_functions", {"object": PATH, "limit": LIMIT}, ["object"])
action("object.inspect", {"object": PATH, "properties": arr(STR, 1), "depth": {"type": "integer", "minimum": 0, "maximum": 8}},
       ["object", "properties"], description="Read named values on instances. Class or struct paths read defaults only. For nested arrays request sufficient depth.")
action("object.set", {"object": PATH, "properties": dict(MAP, minProperties=1)}, ["object", "properties"], True)
action("object.call", {"object": PATH, "function": STR, "arguments": MAP}, ["object", "function"], True,
       "Invoke only runtime-allowlisted functions discovered with object.describe_functions.")
action("content.create_folder", {"path": GAME}, ["path"], True)
action("content.list", {"path": GAME, "recursive": BOOL, "query": {"type": "string"}, "limit": LIMIT})
action("asset.inspect", {"asset": READ_ASSET}, ["asset"], description="Inspect asset identity and exists_on_disk (package file existence; does not prove latest in-memory values were saved).")
BLUEPRINT_PARENT = dict(STR, pattern=r"^/(?:Script|Game|Engine)/[^.'\s]+\.[^/.'\s]+$")
action("asset.search", {"path": READ_ASSET, "recursive": BOOL, "query": {"type": "string"}, "class": STR,
                        "blueprint_parent": BLUEPRINT_PARENT, "limit": LIMIT, "offset": OFFSET})
action("asset.describe_types", {"limit": LIMIT, "offset": OFFSET, "query": STR})
action("asset.create", {**CREATE, "class": PATH, "asset_class": PATH, "factory": PATH}, ["folder", "name"], True,
       anyOf=[{"required": ["class"]}, {"required": ["asset_class"]}, {"required": ["factory"]}])
PRIMITIVE_SOURCES = sorted({path for asset in PRIMITIVE_ASSETS.values() for path in (asset, asset.split('.')[0])})
action("asset.duplicate", {"source": {"anyOf": [GAME, {"enum": PRIMITIVE_SOURCES}]}, "destination": GAME},
       ["source", "destination"], True)
action("asset.save", {k: arr(GAME, 1) for k in ("assets", "asset_paths", "packages", "package_paths")}, mutates=True,
       anyOf=[{"required": [k]} for k in ("assets", "asset_paths", "packages", "package_paths")])
action("material.create", {**CREATE, "base_color": COLOR, "metallic": UNIT, "roughness": UNIT,
                           "emissive_color": dict(COLOR, description="Linear RGBA connected to Emissive Color. RGB above 1 enables HDR emission."),
                           "save": BOOL}, ["folder", "name"], True,
       "Create a material with BaseColor, Metallic, Roughness and optional Emissive Color; saves unless save=false.",
       {"folder": "/Game/Materials", "name": "M_Example", "base_color": [0.1, 0.2, 0.8, 1], "metallic": 1, "roughness": 0.3})
action("material.inspect", {"material": GAME}, ["material"],
       description="Read parameters and emissive_connected. material.create can wire emissive_color to Emissive Color.")
action("material_instance.create", {"folder": GAME, "name": NAME, "parent": GAME, "save": BOOL}, ["folder", "name", "parent"], True)
action("material_instance.set_parameters", {"material_instance": GAME, "scalar": dict(MAP, additionalProperties=NUM),
       "vector": dict(MAP, additionalProperties=COLOR), "static_switch": dict(MAP, additionalProperties=BOOL), "save": BOOL}, ["material_instance"], True)
action("blueprint.create", {**CREATE, "parent_class": PATH, "save": BOOL}, ["folder", "name", "parent_class"], True,
       "Create a Blueprint asset; components are added using blueprint.edit.",
       {"folder": "/Game/Blueprints", "name": "BP_Example", "parent_class": "/Script/Engine.Actor"})
action("blueprint.inspect", {**BLUEPRINT, "component_name": STR, "properties": arr(STR, 1, 64),
                             "depth": {"type": "integer", "minimum": 0, "maximum": 8}}, ["blueprint"])
action("blueprint.compile", {**BLUEPRINT, "save": BOOL}, ["blueprint"], True)
action("blueprint.edit", {**BLUEPRINT, "operations": arr({"anyOf": list(OPERATION_SCHEMAS.values())}, 1, 1000),
       "compile": BOOL, "save": BOOL}, ["blueprint", "operations"], True,
       "Edit components or variables. add_component.attach_to names a direct scene parent. Use reparent_component with component_name and attach_to for existing components. Inspect the hierarchy first. Use set_collision_profile for named collision presets instead of writing body_instance. Compile and save default to true.",
       {"blueprint": "/Game/Blueprints/BP_Example.BP_Example", "operations": [{"operation": "add_variable", "name": "Count", "variable_type": "int"}]})
WIDGET_FIELDS = {"properties": MAP, "slot": MAP, "is_variable": BOOL}
WIDGET_OPERATION = {"anyOf": [
    obj({"operation": {"const": "add"}, "name": NAME, "class": PATH, "parent": NAME, **WIDGET_FIELDS},
        ["operation", "name", "class"]),
    obj({"operation": {"const": "set"}, "name": NAME, **WIDGET_FIELDS}, ["operation", "name"],
        anyOf=[{"required": [key]} for key in WIDGET_FIELDS]),
    obj({"operation": {"const": "reparent"}, "name": NAME, "parent": NAME, "slot": MAP},
        ["operation", "name", "parent"]),
    obj({"operation": {"const": "remove"}, "name": NAME}, ["operation", "name"]),
]}
TRANSITION = obj({"source": NAME, "signal": NAME, "target": NAME, "delay": dict(NUM, minimum=0, maximum=86400),
                  **{field: arr(NAME, 0, 64) for field in ('required_flags', 'blocked_flags', 'set_flags', 'clear_flags')}},
                 ["source", "signal", "target"])
STATE_TARGET = {**BLUEPRINT, "component_name": NAME}
action("blueprint.widget.create", {**CREATE, "save": BOOL}, ["folder", "name"], True,
       "Create a UMG Widget Blueprint. Build its widget tree with blueprint.widget.edit.",
       {"folder": "/Game/UI", "name": "WBP_Status"})
action("blueprint.widget.edit", {**BLUEPRINT, "operations": arr(WIDGET_OPERATION, 1, 200), "save": BOOL},
       ["blueprint", "operations"], True,
       "Edit and compile the UMG tree. First add a root without parent. Use /Script/UMG.* classes, widget properties and slot fields.",
       {"blueprint": "/Game/UI/WBP_Status", "operations": [
           {"operation": "add", "name": "Panel", "class": "/Script/UMG.VerticalBox"},
           {"operation": "add", "name": "Label", "class": "/Script/UMG.TextBlock", "parent": "Panel",
            "properties": {"Text": "Ready"}, "is_variable": True}]})
action("blueprint.widget.inspect", BLUEPRINT, ["blueprint"], False,
       "Read the actual UMG root, widgets, hierarchy, widget properties, panel slots and compile status.",
       {"blueprint": "/Game/UI/WBP_Status"})
action("blueprint.state.configure", {**STATE_TARGET, "initial_state": NAME, "initial_flags": arr(NAME, 0, 64),
       "transitions": arr(TRANSITION, 1, 256), "save": BOOL}, ["blueprint", "component_name", "initial_state", "transitions"], True,
       "Add a per-actor state machine or replace its rules with conflict_mode=update. One timed rule per source, one rule per source/signal.",
       {"blueprint": "/Game/BP_Device", "component_name": "Lifecycle", "initial_state": "Idle",
        "transitions": [{"source": "Idle", "signal": "Activate", "target": "Active"}]})
action("blueprint.state.inspect", STATE_TARGET, ["blueprint", "component_name"], False,
       "Read configured state machine transitions, flags, terminal states and component identity on an Actor Blueprint.",
       {"blueprint": "/Game/BP_Device", "component_name": "Lifecycle"})
action("graph.describe", GRAPH, ["blueprint"])
action("graph.search_functions", {"query": STR, "owner_class": PATH, "offset": OFFSET,
       "limit": dict(LIMIT, maximum=100)}, ["query"],
       description="Find loaded UFunction names and owners before Blueprint creation. Matches any query term. Verify graph pins and compilation separately.")
action("graph.search_nodes", {**GRAPH, "query": {"type": "string"}}, ["blueprint"])
action("graph.describe_node", {"kind": {"enum": list(NODE_SCHEMAS)}}, ["kind"])
action("blueprint.graph.inspect", GRAPH, ["blueprint"])
action("blueprint.graph.refresh_node", {**GRAPH, "node": STR}, ["blueprint", "node"], True,
       "Reconstruct an inspected function call by GUID after the called signature changes, then inspect its pins.")
action("blueprint.graph.add_event_input", {**GRAPH, "node": STR, "parameter_name": NAME,
       "parameter_type": {"enum": ["float", "bool", "int", "string", "vector", "rotator", "name"]}},
       ["blueprint", "node", "parameter_name", "parameter_type"], True,
       "Add a typed parameter to an existing Custom Event by GUID. Compile its Blueprint and inspect caller pins before wiring.")
action("blueprint.graph.add_node", {**GRAPH, "node_id": STR, "node": {"anyOf": list(NODE_SCHEMAS.values())},
       "position": arr(NUM, 2, 2)}, ["blueprint", "node_id", "node"], True)
action("blueprint.graph.connect", {**GRAPH, "from": ENDPOINT, "to": ENDPOINT}, ["blueprint", "from", "to"], True)
action("blueprint.graph.set_pin_value", {**GRAPH, "node": STR, "pin": STR, "value": {"type": "string"}}, ["blueprint", "node", "pin", "value"], True)
action("blueprint.graph.remove_node", {**GRAPH, "node": STR, "node_id": STR}, ["blueprint"], True,
       anyOf=[{"required": ["node"]}, {"required": ["node_id"]}])
action("blueprint.graph.disconnect", {**GRAPH, "from": ENDPOINT, "to": ENDPOINT, "all": BOOL, "node": STR, "pin": STR}, ["blueprint"], True,
       anyOf=[{"required": ["from", "to"]}, {"required": ["all", "node", "pin"], "properties": {"all": {"const": True}}}])
action("level.raycast", {"start": VECTOR, "end": VECTOR, "trace_complex": BOOL}, ["start", "end"],
       description="Trace the first blocking hit in the editor world from start to end in cm. For ground height trace vertically and check hit, location, normal and actor. One ray cannot establish footprint clearance.",
       example={"start": [0, 0, 20000], "end": [0, 0, -20000]})
action("level.open", {"level": GAME, "template": READ_ASSET}, ["level"], True,
       "Standalone. Open an existing /Game map, or supply template to create and open a NEW /Game map. Requires clean packages.",
       {"level": "/Game/Maps/Race", "template": "/Engine/Maps/Templates/Template_Default"})
action("level.inspect", {"query": {"type": "string"}, "class": PATH, "selected_only": BOOL, "actor_path": PATH, "actor_label": STR, "tag": STR,
       "limit": {"type": "integer", "minimum": 1, "maximum": 5000}},
       description="Read actors with label, transform, primitive, material (slot 0 object path), materials (paths by slot), name, class, path and tags. Optional collision evidence reports actor_enabled, enabled (Unreal enum name), pawn_response, simple_collision_count, trace_flag and boxes (local center, rotation and full size, only when all simple shapes are boxes); missing fields are unknown. Filter by tag to find targets for Play assertions.",
       example={"class": "/Script/Engine.PlayerStart", "limit": 100})
action("level.spawn_actor", {**ACTOR, "class": PATH, "asset": READ_ASSET, "level": STR, "transform": TRANSFORM,
       "tags": arr(STR, 0, 32)}, [], True,
       oneOf=[{"required": ["class"]}, {"required": ["asset"]}],
       description="Place an actor in the current world from a class or placeable asset. Set tags to give it stable selectors for inspection and Play assertions. Inspect the level, source and label conflicts first.",
       example={"class": "/Script/Engine.Actor", "actor_label": "ExampleActor", "transform": {"location": [0, 0, 100]}})
action('level.create_primitive', {'shape': {'type': 'string', 'enum': list(PRIMITIVE_ASSETS)},
       'actor_label': STR, 'transform': TRANSFORM, 'color': COLOR, 'metallic': UNIT,
       'roughness': UNIT, 'material': READ_ASSET, 'attach_to': STR}, ['shape', 'actor_label'], True,
       description='Place a cube, sphere, cylinder, cone or plane. Use material for an existing material asset path in slot 0, exclusive with color, metallic and roughness. No asset search, class discovery or new Content Browser package is needed. Coordinates are Unreal centimeters (stock primitives are 100x100x100 cm at scale [1,1,1]; cylinder height/axis is local Z, so horizontal axles along Y use rotation [0, 0, 90] and scale [diameter, diameter, width]). Optional color [r,g,b,a], metallic, roughness apply a surface material; optional attach_to parents the actor under an existing actor_label. Inspect label conflicts and verify identity, shape and transform.',
       example={'shape': 'cube', 'actor_label': 'ExampleBlock', 'transform': {'location': [0, 0, 100]}})
action("level.set_actor_transform", {**ACTOR, "actor_path": PATH, "expected_world": PATH, "transform": TRANSFORM}, ["transform"], True, anyOf=ACTOR_CHOICE)
action("level.delete_actor", {"actor_path": PATH, "confirmed": dict(BOOL, const=True)}, ["actor_path", "confirmed"], True,
       description="Delete one loaded level actor by exact object path after explicit operator confirmation. Does not save.",
       example={"actor_path": "/Game/Example.Example:PersistentLevel.ExampleActor", "confirmed": True})
action("level.set_actor_property", {**ACTOR, "actor_path": PATH, "expected_world": PATH, "property": STR, "value": ANY}, ["property", "value"], True, anyOf=ACTOR_CHOICE)
OPTIONAL_CLASS = {"anyOf": [PATH, {"type": "null"}]}
action("gameplay.inspect_level", description="Read the editor world's GameMode override and its configured default Pawn class. A null override inherits project settings.")
action("gameplay.set_mode", {"world": PATH, "expected_mode": OPTIONAL_CLASS, "game_mode": OPTIONAL_CLASS},
       ["world", "expected_mode", "game_mode"], True,
       description="Set or clear the current level GameMode override. Use world and expected_mode from gameplay.inspect_level. Supply a GameModeBase class path, not a Blueprint asset path. Save only the level after verification.",
       example={"world": "/Game/Maps/Arena.Arena", "expected_mode": None, "game_mode": "/Game/Modes/BP_Mode.BP_Mode_C"})
action("gameplay.inspect_play", description="Read the actual GameMode, local player controller and possessed Pawn in the active Play world. Requires an active Play session. Use exact class predicates to verify startup.")
PLAY_PROPERTY_TARGET = {"anyOf": [
    {"enum": ["game_mode", "pawn"]}, obj({"tag": STR}, ["tag"]), obj({"actor_path": PATH}, ["actor_path"]),
]}
PLAY_SCALAR = {"anyOf": [BOOL, NUM, {"type": "string"}, {"type": "null"}]}
PLAY_STATE = obj({"target": PLAY_PROPERTY_TARGET,
                 "component_name": NAME,
                 "properties": dict(MAP, minProperties=1, maxProperties=32, additionalProperties=PLAY_SCALAR)},
                ["target", "properties"])
PLAY_STEP = {"anyOf": [
    obj({"kind": {"const": "assert_state"}, **PLAY_STATE["properties"]}, ["kind", "target", "properties"]),
    obj({"kind": {"const": "wait_state"}, **PLAY_STATE["properties"],
         "timeout": dict(NUM, minimum=0.01, maximum=60)}, ["kind", "target", "properties", "timeout"]),
    obj({"kind": {"const": "invoke_event"}, "target": PLAY_PROPERTY_TARGET, "event": NAME,
         "component_name": NAME, "accepted": BOOL,
         "arguments": dict(MAP, maxProperties=32, additionalProperties=PLAY_SCALAR),
         "effects": arr(PLAY_STATE, 1, 16), "timeout": dict(NUM, minimum=0.01, maximum=60)},
        ["kind", "target", "event", "effects"]),
    obj({"kind": {"const": "assert_widget"}, "widget_class": GAME, "widget_name": NAME,
         "text": STR, "visibility": {"enum": ["Visible", "Collapsed", "Hidden", "HitTestInvisible", "SelfHitTestInvisible"]},
         "in_viewport": BOOL}, ["kind", "widget_class", "widget_name"],
        anyOf=[{"required": ["text"]}, {"required": ["visibility"]}, {"required": ["in_viewport"]}]),
    obj({'kind': {'const': 'assert_mapping_context'}, 'asset': GAME, 'active': BOOL},
        ['kind', 'asset', 'active']),
    obj({'kind': {'const': 'release_pawn'}}, ['kind']),
    obj({'kind': {'const': 'repossess_pawn'}}, ['kind']),
    obj({"kind": {"const": "wait"}, "seconds": dict(NUM, minimum=0.01, maximum=60)}, ["kind", "seconds"]),
    obj({"kind": {"const": "capture_transform"}, "target": PLAY_PROPERTY_TARGET}, ["kind", "target"]),
    obj({"kind": {"const": "assert_transform_delta"}, "target": PLAY_PROPERTY_TARGET,
         "axis": {"enum": ["distance", "horizontal", "x", "y", "z", "yaw", "pitch", "roll"]},
         "operator": {"enum": ["gte", "lte"]}, "value": NUM},
        ["kind", "target", "axis", "operator", "value"]),
    obj({"kind": {"const": "move_pawn"}, "location": VECTOR}, ["kind", "location"]),
    obj({"kind": {"const": "input_action"}, "asset": READ_ASSET, "value": arr(dict(NUM, minimum=-1, maximum=1), 3, 3),
         "duration": dict(NUM, minimum=0.01, maximum=60),
         "concurrent": arr(obj({"asset": READ_ASSET, "value": arr(dict(NUM, minimum=-1, maximum=1), 3, 3)},
                               ["asset", "value"]), 1, 3)},
        ["kind", "asset", "value"]),
    obj({"kind": {"const": "assert_pawn_displacement"}, "axis": {"enum": ["horizontal", "z", "distance"]},
         "minimum": dict(NUM, minimum=0.001)}, ["kind", "axis", "minimum"]),
    obj({"kind": {"const": "assert_overlap"}, "tag": STR, "actor_path": PATH, "equals": BOOL}, ["kind", "equals"],
        oneOf=[{"required": ["tag"]}, {"required": ["actor_path"]}]),
    obj({"kind": {"const": "assert_property"}, "target": PLAY_PROPERTY_TARGET,
         "property": NAME, "equals": {"anyOf": [BOOL, NUM, {"type": "string"}, {"type": "null"}]}},
        ["kind", "target", "property", "equals"]),
    obj({"kind": {"const": "capture_property"}, "target": PLAY_PROPERTY_TARGET, "property": NAME},
        ["kind", "target", "property"]),
    obj({"kind": {"const": "assert_property_delta"}, "target": PLAY_PROPERTY_TARGET, "property": NAME,
         "operator": {"enum": ["gte", "lte"]}, "value": NUM},
        ["kind", "target", "property", "operator", "value"]),
]}
for _step in PLAY_STEP['anyOf']:
    if _step['properties']['kind']['const'].startswith('assert_'):
        _step['properties']['timeout'] = dict(NUM, minimum=0.01, maximum=60)


def play_duration(steps):
    return sum(s.get('seconds', s.get('duration', s.get('timeout', 2 if s.get('kind', '').startswith('assert_') or s.get('kind') == 'invoke_event' else 0)))
               for s in steps)


action("gameplay.verify_startup", {"world": PATH, "game_mode": PATH, "pawn": PATH, "steps": arr(PLAY_STEP, 1, 32)},
       ["world", "game_mode", "pawn"], True,
       description="Run standalone Play with 32 ordered steps and 90 seconds of waits/holds/assertions total. Use input_action duration and concurrent for held Enhanced Input. Capture transforms before asserting signed deltas in cm/degrees. Stop Play first.")
action("project.inspect_state", {"package_paths": arr(GAME, 0, 200)}, description="Read dirty content/map packages and dependencies of explicitly requested packages.")
action("project.save", {"save_level": BOOL, "save_assets": BOOL, "asset_paths": arr(GAME, 1)}, mutates=True,
       description="Save only the current level by default. With save_assets=true provide asset_paths and explicitly request save_level=true only if also saving the map.")
action("backend.capabilities")
action("backend.describe", {"backend": STR}, ["backend"])
action("backend.operation", {"backend": STR, "operation": {"enum": ["validate", "inspect", "mutate", "diagnostics"]}, "payload": MAP},
       ["backend", "operation"], True)
action("recipe.validate", {"recipe": MAP}, ["recipe"])
action("recipe.execute", {"recipe": MAP}, ["recipe"], True)

# Canonical semantics are installed with the runtime contract as well as the CLI.
PURPOSES = {
    "asset.create": "Create assets by class or factory. For static mesh geometry use asset.duplicate from /Engine/BasicShapes instead.",
    "asset.describe_types": "Find types and factories by class or factory path. Matches any space-separated query term before pagination.",
    "asset.duplicate": "Copy a /Game asset or built-in /Engine/BasicShapes primitive to a new /Game path. Save and inspect geometry.",
    "asset.save": "Save specified assets; use concrete discovered asset paths.",
    "asset.search": "Find existing assets under /Game or read-only /Engine. Use blueprint_parent to find Blueprint assets by generated-class ancestry, including indirect descendants; class filters the asset type itself.",
    "backend.capabilities": "List available backends and their capabilities.",
    "backend.describe": "Read a backend's supported operations and schemas before calling it.",
    "backend.operation": "Invoke a described backend operation; operation=mutate changes state.",
    "blueprint.compile": "Compile a Blueprint and inspect compiler diagnostics; compilation alone does not verify gameplay.",
    "blueprint.graph.add_node": "Add a described graph node; discover node kinds, functions and pins first.",
    "blueprint.graph.connect": "Connect existing graph pins using exact inspected node/pin identifiers.",
    "blueprint.graph.disconnect": "Disconnect an inspected graph connection.",
    "blueprint.graph.inspect": "Inspect a Blueprint graph's current nodes, pins and connections.",
    "blueprint.graph.remove_node": "Remove an existing graph node identified by inspection.",
    "blueprint.graph.set_pin_value": "Set an inspected pin's default value using its actual type.",
    "blueprint.inspect": "Inspect Blueprint components, hierarchy and compilation. components records include component_name, parent, children, is_root and hierarchy_known. Check parent only with hierarchy_known=true. Request properties by name on component_name or, if omitted, the generated class defaults. Read properties.<name>.",
    "content.create_folder": "Create a Content Browser directory under /Game; inspect whether it already exists.",
    "content.list": "List assets/directories under a Content Browser path and check directory_exists.",
    "graph.describe": "Discover the graph bridge capabilities for a Blueprint.",
    "graph.describe_node": "Read the schema for a supported node kind before adding one.",
    "graph.search_nodes": "Search supported generic node kinds by kind/title in an existing Blueprint graph. This does not discover reflected function names or input action bindings.",
    "level.set_actor_property": "Set a reflected property on an inspected actor; discover property names/types first.",
    "level.set_actor_transform": "Change an identified actor's location, rotation or scale.",
    "level.spawn_actor": "Place an actor in the world from exactly one existing class or placeable asset. Reuse content; asset factories are for creating Content Browser packages, not scene placement.",
    "material.inspect": "Read parameters and emissive_connected. material.create can wire emissive_color to Emissive Color.",
    "material_instance.create": "Create a material instance with an inspected parent material.",
    "material_instance.set_parameters": "Set named scalar/vector parameters exposed by the parent material.",
    "object.describe": "Discover readable fields on objects, classes or script structs. Partial results do not prove absence or write access.",
    "object.describe_functions": "Discover runtime-allowlisted functions and argument schemas before object.call.",
    "object.set": "Set discovered reflected editor properties; inspect current values and types first.",
    "recipe.execute": "Execute a validated bounded recipe; it may mutate project state.",
    "recipe.validate": "Validate a recipe without executing its changes.",
    "system.capabilities": "Read runtime availability and supported action names; this is not project-state inspection.",
}
RESULTS = {
    'level.raycast': 'hit boolean. On a blocking hit, location (impact point in cm), normal, distance in cm and optional actor_path and actor_label.',
    'level.create_primitive': 'Native actor identity, primitive, source asset/class and created/reused/updated flags. Verify the same actor and its geometry/transform with level.inspect.',
    'system.capabilities': 'Runtime version, available action names and backend/graph availability.',
    'system.describe_actions': 'Canonical argument schemas, mutation flags and examples for registered actions.',
    'object.describe': 'Object identity, property names, discovery source and completeness. Use the returned object path for object.inspect.',
    'object.describe_functions': 'Runtime-allowlisted functions and their argument metadata.',
    'object.inspect': 'Exact object identity and requested reflected property values in properties.',
    'object.set': 'Native confirmation of changed reflected properties; read them back with object.inspect.',
    'object.call': 'Native allowlisted function result; return shape depends on discovered function.',
    'content.list': 'path, directory_exists, assets, total, truncated. A truncated list does not prove absence.',
    'content.create_folder': 'Directory path and created/reused flags.',
    'asset.inspect': 'path, name, class, package, asset_class, exists_on_disk; absence produces an error.',
    'asset.search': 'Paginated asset records with identity, total and truncation/offset information.',
    'asset.describe_types': 'Paginated supported asset classes and factory identities.',
    'asset.create': 'Created/reused asset identity; read back with asset.inspect.',
    'asset.duplicate': 'Duplicated asset identity at the destination.',
    'asset.save': 'Native confirmations of the assets/packages actually saved.',
    'material.create': 'Created material asset_path; saves BaseColor, Metallic, Roughness and optional EmissiveColor.',
    'material.inspect': 'path, class, named parameters, and emissive_connected when inspecting a base material; parent for instances.',
    'material_instance.create': 'Created material instance asset_path and parent relationship.',
    'material_instance.set_parameters': 'Names of changed scalar/vector/static switch parameters and material_instance identity; saves the instance unless save=false.',
    'blueprint.create': 'Created Blueprint asset_path and parent class.',
    'blueprint.inspect': 'Blueprint identity, components with direct hierarchy, compile state and optional named values. Match component_name and parent in the same record with hierarchy_known=true. Null parent alone does not establish a root.',
    'blueprint.compile': 'Native compiler diagnostics/status; does not prove requested gameplay works.',
    'blueprint.edit': 'Native results for declared component/variable operations; compile/save follow arguments.',
    'level.inspect': 'actors with exact name, label, class, path, location, rotation, scale, material (slot 0) and materials (paths by slot, null for empty); total and truncated. Optional collision contains actor_enabled, enabled, pawn_response, simple_collision_count, trace_flag and boxes (local center/rotation/full size, only for exclusively box geometry). Enum member names are uppercase. Missing fields mean unknown, not disabled.',
    'level.open': 'world (active map object path), created (bool). Verify gameplay.inspect_level.world.',
    'level.spawn_actor': 'Spawned actor identity and native state; verify its transform with level.inspect.',
    'level.set_actor_transform': 'Native actor identity and transform mutation result.',
    'level.set_actor_property': 'Native actor identity and reflected property mutation result.',
    'project.save': 'Native level/assets save confirmations.',
    'backend.capabilities': 'Registered backend names and availability.',
    'backend.describe': 'The selected backend capabilities and operation payload contracts.',
    'backend.operation': 'Result of the described backend operation; payload/result schemas are backend-specific.',
    'recipe.validate': 'Expanded recipe validation result without native mutations.',
    'recipe.execute': 'Per-command recipe outcomes and changed objects; partial/unknown outcomes require inspection.',
}
ACTOR_RESULT = obj({'name': STR, 'label': STR, 'class': PATH, 'path': PATH, 'primitive': {'enum': list(PRIMITIVE_ASSETS)},
                    'editor_hidden': BOOL,
                    'location': VECTOR, 'rotation': VECTOR, 'scale': VECTOR, 'color': COLOR, 'metallic': UNIT, 'roughness': UNIT, 'attach_to': STR, 'hidden': BOOL,
                    'material': ANY, 'materials': arr(ANY), 'tags': arr(STR), 'static_mesh': READ_ASSET, 'bounds': obj({'origin': VECTOR, 'extent': VECTOR}),
                    'collision': obj({'actor_enabled': BOOL, 'enabled': STR, 'pawn_response': STR,
                                      'simple_collision_count': {'type': 'integer', 'minimum': 0}, 'trace_flag': STR,
                                      'effective_trace_flag': STR,
                                      'boxes': arr(obj({'center': VECTOR, 'rotation': VECTOR, 'size': VECTOR},
                                                       ['center', 'rotation', 'size']))})})


def PARAMETER_RESULT(value):
    return obj({'name': STR, 'value': value})


GRAPH_IDENTITIES = {'input_action': GAME, 'function_name': STR, 'owner_class': PATH}
GRAPH_PIN_FIELDS = {'name': STR, 'direction': {'enum': ['input', 'output']},
                    'category': {'type': 'string'}, 'subcategory': {'type': 'string'},
                    'default_value': {'type': 'string'}, 'linked_to': arr(STR)}

RESULT_SCHEMAS = {
    'blueprint.widget.inspect': obj({'blueprint': PATH, 'success': BOOL, 'compile_status': STR, 'root': {'type': 'string'},
        'widgets': arr(obj({'name': NAME, 'class': PATH, 'parent': {'type': 'string'}, 'children': arr(STR),
                            'properties': MAP, 'is_variable': BOOL, 'slot': obj({'class': {'type': 'string'}, 'properties': MAP})}))}),
    'blueprint.state.inspect': obj({**STATE_TARGET, 'initial_state': NAME, 'initial_flags': arr(NAME),
        'transitions': arr(TRANSITION), 'terminal_states': arr(NAME), 'compile_status': STR}),
    'graph.search_functions': obj({'matches': arr(obj({'owner_class': PATH, 'function': STR, 'path': PATH,
                                                       'python_signature': STR}), 0, 100),
                                   'total': NUM, 'offset': OFFSET, 'has_more': BOOL}),
    'graph.describe': obj({'success': BOOL, 'blueprint': PATH, 'graph': STR, 'node_count': NUM,
                            'parent_class': {'type': 'string'}, 'generated_class': {'type': 'string'}}),
    'graph.describe_node': obj({'success': BOOL, 'node_spec': obj({'kind': STR, 'title': STR,
                                 'description': STR, 'available': BOOL, 'parameters': arr(STR)})}),
    'graph.search_nodes': obj({'success': BOOL, 'blueprint': PATH, 'graph': STR,
                               'query': {'type': 'string'}, 'matches': arr(obj({'kind': STR, 'title': STR,
                                   'description': STR, 'available': BOOL, 'parameters': arr(STR)})),
                               'total': NUM, 'ambiguous': BOOL}),
    'blueprint.graph.inspect': obj({'success': BOOL, 'blueprint': PATH, 'graph': STR,
        'nodes': arr(obj({**GRAPH_IDENTITIES, 'guid': STR, 'class': PATH, 'title': {'type': 'string'}, 'x': NUM, 'y': NUM,
            'pins': arr(obj(GRAPH_PIN_FIELDS))})),
        'pins': arr(obj({**GRAPH_IDENTITIES, 'node_guid': STR, 'node_title': {'type': 'string'}, 'node_class': PATH, **GRAPH_PIN_FIELDS})),
        'connections': arr(obj({side: obj({**GRAPH_IDENTITIES, 'guid': STR, 'class': PATH, 'title': {'type': 'string'}, 'pin': STR})
                                for side in ('from', 'to')}))}),
    'asset.describe_types': obj({'classes': arr(STR), 'classes_total': NUM, 'classes_offset': OFFSET,
                                 'classes_has_more': BOOL, 'factories': arr(obj({'factory': PATH,
                                     'class': {'anyOf': [PATH, {'const': None}]}})),
                                 'factories_total': NUM, 'factories_offset': OFFSET,
                                 'factories_has_more': BOOL, 'limit': LIMIT}),
    'gameplay.inspect_level': obj({'world': PATH, 'game_mode': OPTIONAL_CLASS, 'default_pawn': OPTIONAL_CLASS}),
    'gameplay.inspect_play': obj({'world': PATH, 'game_mode': OPTIONAL_CLASS, 'controller': OPTIONAL_CLASS,
                                 'pawn': OPTIONAL_CLASS}),
    'gameplay.verify_startup': obj({'world': PATH, 'game_mode': PATH, 'controller': PATH,
                                   'pawn': PATH, 'steps': arr(MAP, 1, 32)}),
    'level.raycast': obj({'hit': BOOL, 'location': VECTOR, 'normal': VECTOR, 'distance': NUM,
                          'actor_label': STR, 'actor_path': PATH}, ['hit']),
    'level.inspect': obj({'actors': arr(ACTOR_RESULT, 0, 5000), 'total': dict(NUM, minimum=0), 'truncated': BOOL}),
    'content.list': obj({'path': GAME, 'directory_exists': BOOL, 'assets': arr(STR), 'total': dict(NUM, minimum=0), 'truncated': BOOL}),
    'asset.inspect': obj({'path': PATH, 'name': STR, 'class': PATH, 'package': PATH, 'asset_class': ANY,
                          'lod_count': NUM, 'lod0_vertices': NUM, 'lod0_triangles': NUM,
                          'exists_on_disk': {'anyOf': [BOOL, {'const': None}]}}),
    'material.inspect': obj({'path': PATH, 'class': PATH, 'parent': ANY, 'expression_count': NUM, 'emissive_connected': BOOL,
                             'scalar_parameters': arr(PARAMETER_RESULT(NUM)), 'vector_parameters': arr(PARAMETER_RESULT(COLOR)),
                             'static_switch_parameters': arr(PARAMETER_RESULT(BOOL))}),
    'object.inspect': obj({'object': PATH, 'class': PATH, 'properties': MAP, 'depth': NUM, 'type_kind': {'const': 'struct'}}),
    'object.describe': obj({'object': PATH, 'class': PATH, 'properties': arr(obj({'name': STR})), 'truncated': BOOL,
                            'offset': OFFSET, 'total': NUM, 'has_more': BOOL, 'type_kind': {'const': 'struct'},
                            'discovery_available': BOOL, 'discovery_source': STR, 'discovery_complete': BOOL}),
    'blueprint.inspect': obj({'path': PATH, 'parent_class': ANY, 'generated_class': ANY, 'compile_status': STR,
                              'inspected_object': PATH, 'properties': MAP,
                              'components': arr(obj({'name': STR, 'class': PATH, 'path': PATH, 'relative_location': VECTOR,
                                  'component_name': STR, 'parent': {'oneOf': [STR, {'type': 'null'}]},
                                  'children': arr(STR), 'hierarchy_known': BOOL, 'is_root': BOOL,
                                  'relative_rotation': VECTOR, 'relative_scale': VECTOR, 'materials': arr(ANY),
                                  'static_mesh': ANY, 'collision_profile_name': STR})), 'graphs': arr(ANY)}),
}
WORKFLOWS = {
    'gameplay': {'purpose': 'Configure a level to run a GameMode and verify the active player and mode in Play.',
                 'procedure': 'Discover existing GameModeBase and Pawn Blueprint assets by ancestry. Inspect level settings, assign the chosen GameMode class, read it back and save the level explicitly. In an active Play session inspect the real mode and possessed Pawn.',
                 'avoid': 'Treating editor configuration or possession as proof that movement, scoring, damage or win conditions work.'},
    'scene': {'purpose': 'Place, move or configure objects in the current level/map (сцена, карта, объекты уровня).',
              'procedure': 'Inspect level actors/transforms/bounds. Use level.create_primitive for built-in geometry; it needs no asset discovery. Use level.spawn_actor for other existing placeable assets/classes. Verify exact identity, primitive/source mesh and transform. Bind every actor check to its label/name/path in the SAME contains predicate, never to an arbitrary array index.',
              'avoid': 'Creating a new Content Browser package or discovering asset factories just to place existing content.'},
    'assets': {'purpose': 'Create, duplicate or inspect reusable Content Browser packages (ассеты, ресурсы).',
               'procedure': 'Search existing packages. Only for NEW package creation discover supported factories/types; create under /Game and verify identity/persistence.',
               'avoid': 'Treating asset creation as placing an actor in a level. /Engine is read-only source content.'},
    'materials': {'purpose': 'Create surface materials or edit material-instance parameters (материалы, параметры).',
                  'procedure': 'Inspect current parameters and target identities, edit declared values, read them back; save only as required.', 'avoid': 'Assuming arbitrary parameter names or editing an actor instead of its material.'},
    'blueprints': {'purpose': 'Create or edit reusable Blueprint classes/components (классы, компоненты).',
                   'procedure': 'Find reusable Blueprint classes with asset.search using blueprint_parent and a known base class path. Inspect the selected Blueprint and its graph before depending on its behavior. Discover reflected component/property types, edit and compile; verify components and values.', 'avoid': 'Inferring gameplay behavior from an asset name, class ancestry, or successful compilation.'},
    'graphs': {'purpose': 'Edit visual logic with native graph bridge (логика, графы).',
               'procedure': 'Discover supported node kinds/functions, inspect graph and pins, edit, compile and verify connections.', 'avoid': 'Guessing pins, GUIDs or unavailable node types.'},
    'reflection': {'purpose': 'Read or edit reflected properties/functions of an exact existing object.',
                   'procedure': 'Discover object properties and allowlisted functions; read actual values, edit with concrete identity and verify.', 'avoid': 'Guessing properties or executing arbitrary functions/code.'},
    'backends': {'purpose': 'Use registered adapter capabilities beyond direct tools.',
                 'procedure': 'Read backend.capabilities and backend.describe; call only registered operations with actual payload contracts.', 'avoid': 'Assuming theoretical Unreal abilities are registered or permitted.'},
    'content': {'purpose': 'Organize Content Browser directories.', 'procedure': 'Inspect directory, create if needed and read back directory_exists.', 'avoid': 'Confusing a Content Browser folder with a world location.'},
}

# Executable discovery dependencies belong to the tool contract, not user text.
DISCOVERY = {
    'blueprint.widget.create': ['asset.search'],
    'blueprint.widget.edit': ['blueprint.widget.inspect', 'object.describe'],
    'blueprint.state.configure': ['blueprint.inspect', 'blueprint.state.inspect'],
    'level.open': ['project.inspect_state', 'asset.search'],
    'gameplay.verify_startup': ['gameplay.inspect_level', 'level.inspect', 'asset.search'],
    'gameplay.set_mode': ['gameplay.inspect_level', 'asset.search'],
    'level.create_primitive': ['level.inspect'],
    'content.create_folder': ['content.list'],
    'asset.create': ['asset.describe_types', 'content.list'], 'asset.duplicate': ['asset.inspect', 'content.list'],
    'asset.save': ['asset.inspect'], 'blueprint.create': ['content.list'],
    'blueprint.edit': ['asset.search', 'blueprint.inspect', 'object.describe'], 'blueprint.compile': ['blueprint.inspect'],
    'level.spawn_actor': ['level.inspect', 'asset.search'], 'level.set_actor_transform': ['level.inspect'],
    'level.set_actor_property': ['level.inspect', 'object.describe'], 'material.create': ['content.list'],
    'material_instance.create': ['material.inspect'], 'material_instance.set_parameters': ['material.inspect'],
    'object.set': ['object.describe', 'object.inspect'], 'object.call': ['object.describe_functions'],
    'backend.operation': ['backend.capabilities', 'backend.describe'], 'backend.describe': ['backend.capabilities'],
    'blueprint.graph.add_node': ['asset.search', 'blueprint.graph.inspect', 'graph.describe_node', 'graph.search_functions'],
    'blueprint.graph.add_event_input': ['blueprint.graph.inspect'],
    'blueprint.graph.refresh_node': ['blueprint.graph.inspect'],
    'blueprint.graph.connect': ['blueprint.graph.inspect'], 'blueprint.graph.disconnect': ['blueprint.graph.inspect'],
    'blueprint.graph.remove_node': ['blueprint.graph.inspect'], 'blueprint.graph.set_pin_value': ['blueprint.graph.inspect'],
}
DISCOVERY_PROBES = {
    'gameplay.verify_startup': [{'action': 'gameplay.inspect_level', 'arguments': {}},
                                {'action': 'level.inspect', 'arguments': {'limit': 16}},
                                {'action': 'asset.search', 'arguments': {'path': '/Game', 'class': 'InputAction', 'limit': 16}}],
    'gameplay.set_mode': [{'action': 'gameplay.inspect_level', 'arguments': {}}],
    'blueprint.edit': [],
    'blueprint.graph.add_node': [],
    'level.spawn_actor': [{'action': 'level.inspect', 'arguments': {}},
                          {'action': 'asset.search', 'arguments': {'path': '/Game', 'limit': 30}},
                          {'action': 'asset.search', 'arguments': {'path': '/Engine/BasicShapes', 'limit': 50}}],
}
VERIFICATION_ACTIONS = {
    'blueprint.widget.create': ['blueprint.widget.inspect', 'asset.inspect'],
    'blueprint.widget.edit': ['blueprint.widget.inspect', 'asset.inspect'],
    'blueprint.state.configure': ['blueprint.state.inspect', 'blueprint.inspect'],
    'gameplay.verify_startup': ['gameplay.verify_startup'],
    'level.open': ['gameplay.inspect_level'],
    'gameplay.set_mode': ['gameplay.inspect_level', 'gameplay.verify_startup'],
    'level.create_primitive': ['level.inspect'],
    'content.create_folder': ['content.list'], 'asset.create': ['asset.inspect'],
    'asset.duplicate': ['asset.inspect'], 'asset.save': ['asset.inspect'],
    'material.create': ['material.inspect', 'asset.inspect'],
    'material_instance.create': ['material.inspect', 'asset.inspect'],
    'material_instance.set_parameters': ['material.inspect', 'asset.inspect'],
    'blueprint.create': ['blueprint.inspect', 'asset.inspect'], 'blueprint.edit': ['blueprint.inspect'],
    'blueprint.compile': ['blueprint.inspect'], 'level.spawn_actor': ['level.inspect', 'asset.inspect'],
    'level.set_actor_transform': ['level.inspect'], 'level.set_actor_property': ['level.inspect', 'object.inspect'],
    'object.set': ['object.inspect'], 'object.call': ['object.inspect', 'level.inspect'],
    'level.delete_actor': ['level.inspect'], 'project.save': ['asset.inspect', 'level.inspect'], 'recipe.execute': ['level.inspect', 'asset.inspect'],
    **{name: ['blueprint.graph.inspect', 'blueprint.inspect'] for name in ACTION_METADATA if name.startswith('blueprint.graph.') and ACTION_METADATA[name]['mutates']},
}

for _name, _meta in ACTION_METADATA.items():
    _prefix = _name.split('.')[0]
    _meta['workflow'] = ('graphs' if _prefix == 'graph' or _name.startswith('blueprint.graph.') else
                         {'level': 'scene', 'asset': 'assets', 'material': 'materials', 'material_instance': 'materials',
                          'blueprint': 'blueprints', 'object': 'reflection', 'backend': 'backends', 'content': 'content',
                          'gameplay': 'gameplay'}.get(_prefix))
    _meta['discovery'] = DISCOVERY.get(_name, [])
    _meta['verification_actions'] = VERIFICATION_ACTIONS.get(_name)
    _meta['discovery_probes'] = copy.deepcopy(DISCOVERY_PROBES.get(_name,
        [{'action': name, 'arguments': {}} for name in _meta['discovery'] if not ACTION_SCHEMAS[name].get('required')]))
    _purpose = _meta['description'] or PURPOSES.get(_name, _name)
    _meta['description'] = _purpose
    _meta['result_schema'] = copy.deepcopy(RESULT_SCHEMAS.get(_name, {}))
    _meta['usage'] = {
        'purpose': _purpose,
        'required_arguments': ACTION_SCHEMAS[_name]['required'],
        'access': 'write' if _meta['mutates'] else 'read',
        'prerequisites': ('Inspect level and label conflicts. Choose a declared shape; no class, asset path or factory discovery is needed.' if _name == 'level.create_primitive' else 'Use exact native paths; inspect existing targets and reflected schemas before edits. Backend operations require backend.describe.'),
        'limits': 'Only declared arguments and runtime-available actions; no arbitrary code. References target earlier commands and require depends_on. Backend permission fields must be literal strings.',
        'result': RESULTS.get(_name, 'Graph bridge node/pin/connection metadata or native edit result for the specified Blueprint/graph. Discover exact node and pin identities before edits.'),
        'side_effects': 'May change project objects; save behavior follows the action contract.' if _meta['mutates'] else 'No project mutation.',
        'permissions': ['project.write'] if _meta['mutates'] else ['project.read'],
        'success': 'Successful native response plus independent read-back of requested postconditions; execution alone does not prove completion.',
        'errors': ['Contract/argument validation failure', 'Unavailable runtime capability or dependency', 'Native execution failure; inspect partial changes', 'Unknown transport outcome; never replay'],
    }


def _sample(schema, key=""):
    if "const" in schema:
        return schema["const"]
    if "enum" in schema:
        return schema["enum"][0]
    kind = schema.get("type")
    if kind == "object":
        props = dict(schema.get("properties", {}))
        required = list(schema.get("required", []))
        if "anyOf" in schema:
            branch = schema["anyOf"][0]
            props.update(branch.get("properties", {})); required += branch.get("required", [])
        result = {name: _sample(props.get(name, {}), name) for name in required}
        if schema.get("minProperties", 0) and not result:
            result["ExampleProperty"] = None
        return result
    if kind == "array":
        return [_sample(schema.get("items", {})) for _ in range(schema.get("minItems", 0))]
    if kind == "boolean":
        return False
    if kind in {"number", "integer"}:
        return schema.get("minimum", 0)
    if kind == "string":
        if key in {"class", "parent_class", "owner_class", "component_type", "factory", "target_class"}:
            return "/Script/Engine.Actor"
        if schema.get("pattern", "").startswith("^/"):
            return "/Game/Examples/Example.Example"
        return "Example"
    if "anyOf" in schema:
        return _sample(schema["anyOf"][0], key)
    return None


for _name, _meta in ACTION_METADATA.items():
    if not _meta["example"]["arguments"]:
        _meta["example"]["arguments"] = _sample(ACTION_SCHEMAS[_name])


# Compatibility views are generated, never independently maintained.
ACTION_ARGUMENTS = {name: tuple(schema["properties"]) for name, schema in ACTION_SCHEMAS.items()}
MUTATING_ACTIONS = {name for name, meta in ACTION_METADATA.items() if meta["mutates"]}
ACTION_CONTRACT = {name: (meta["mutates"], {k: ACTION_SCHEMAS[name]["properties"][k].get("type", "any")
                  for k in ACTION_SCHEMAS[name]["required"]}, not meta["mutates"]) for name, meta in ACTION_METADATA.items()}
CONTRACT_FINGERPRINT = hashlib.sha256(json.dumps({
    name: {key: meta[key] for key in ("arguments_schema", "result_schema", "mutates")}
    for name, meta in ACTION_METADATA.items()
}, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def describe_contract(actions=None):
    names = set(ACTION_METADATA) if actions is None else set(actions)
    return [copy.deepcopy(ACTION_METADATA[n]) for n in sorted(names & set(ACTION_METADATA))]


def is_mutating(command):
    if command.get("action") == "backend.operation":
        operation = command.get("arguments", {}).get("operation")
        return not isinstance(operation, str) or operation not in {"validate", "inspect", "diagnostics"}
    return command.get("action") in MUTATING_ACTIONS


def references(value):
    if isinstance(value, dict):
        if "$ref" in value:
            if set(value) != {"$ref"} or not isinstance(value["$ref"], str) or not value["$ref"]:
                raise ActionValidationError("$ref must be a standalone non-empty string reference", "invalid_reference")
            yield value["$ref"]
        else:
            for item in value.values():
                yield from references(item)
    elif isinstance(value, list):
        for item in value:
            yield from references(item)


def check(value, schema, path, allow_refs=True, depth=0):
    if depth > 40:
        raise ActionValidationError(path + ": nesting limit exceeded", "invalid_arguments")
    if allow_refs and isinstance(value, dict) and set(value) == {"$ref"}:
        return  # Validate reference ordering separately and resolved type before execution.
    if 'oneOf' in schema:
        passed, errors = 0, []
        for branch in schema['oneOf']:
            try:
                check(value, branch, path, allow_refs, depth + 1)
                passed += 1
            except ActionValidationError as exc:
                errors.append(str(exc)[:300])
        if passed != 1:
            raise ActionValidationError(path + ': expected exactly one supported alternative; ' + ' | '.join(errors[:6]), 'invalid_arguments')
    if "anyOf" in schema:
        branches = schema["anyOf"]
        if isinstance(value, dict):
            for discriminator in ("operation", "kind"):
                if discriminator in value:
                    matched = [b for b in branches if b.get("properties", {}).get(discriminator, {}).get("const") == value[discriminator]]
                    if matched:
                        branches = matched
        errors = []
        for branch in branches:
            try:
                check(value, branch, path, allow_refs, depth + 1)
                break
            except ActionValidationError as exc:
                errors.append(str(exc))
        else:
            raise ActionValidationError(path + ": no supported alternative; " + " | ".join(errors), "invalid_arguments")
    if "const" in schema and (value != schema["const"] or isinstance(value, bool) != isinstance(schema['const'], bool)):
        raise ActionValidationError(path + ": expected " + repr(schema["const"]), "invalid_arguments")
    if "enum" in schema and value not in schema["enum"]:
        raise ActionValidationError(path + ": expected one of " + repr(schema["enum"]), "invalid_arguments")
    kind = schema.get("type")
    types = {"string": isinstance(value, str), "boolean": isinstance(value, bool), "object": isinstance(value, dict),
             "array": isinstance(value, list), "number": isinstance(value, (int, float)) and not isinstance(value, bool),
             "integer": isinstance(value, int) and not isinstance(value, bool), "null": value is None}
    if kind and not types.get(kind, False):
        raise ActionValidationError(path + ": must be " + kind, "invalid_arguments")
    if isinstance(value, str):
        if len(value) < schema.get("minLength", 0) or len(value) > schema.get('maxLength', math.inf) or ("pattern" in schema and not re.search(schema["pattern"], value)):
            raise ActionValidationError(path + ": invalid string or path", "invalid_arguments")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if ((isinstance(value, float) and not math.isfinite(value))
                or value < schema.get("minimum", -math.inf) or value > schema.get("maximum", math.inf)
                or value <= schema.get('exclusiveMinimum', -math.inf)
                or value >= schema.get('exclusiveMaximum', math.inf)):
            raise ActionValidationError(path + ": number outside supported range", "invalid_arguments")
    if isinstance(value, list):
        if len(value) < schema.get("minItems", 0) or len(value) > schema.get("maxItems", 1000000):
            raise ActionValidationError(path + ": invalid array length", "invalid_arguments")
        for i, item in enumerate(value):
            check(item, schema.get("items", {}), path + "[{}]".format(i), allow_refs, depth + 1)
    if isinstance(value, dict):
        for key in schema.get("required", []):
            if key not in value:
                raise ActionValidationError(path + ": requires argument " + key, "missing_argument")
        if len(value) < schema.get("minProperties", 0):
            raise ActionValidationError(path + ": must not be empty", "invalid_arguments")
        if len(value) > schema.get('maxProperties', math.inf):
            raise ActionValidationError(path + ": too many properties", "invalid_arguments")
        props = schema.get("properties", {})
        additional = schema.get("additionalProperties", True)
        for key, item in value.items():
            if key not in props and additional is False:
                raise ActionValidationError(path + ": unknown field " + key, "invalid_arguments")
            child = props.get(key, additional if isinstance(additional, dict) else {})
            check(item, child, path + "." + key, allow_refs, depth + 1)


def validate_arguments(action_name, arguments, allow_refs=True):
    if not isinstance(action_name, str) or action_name not in ACTION_SCHEMAS:
        raise ActionValidationError("Unsupported action: " + str(action_name), "unsupported_action")
    if action_name == "backend.operation" and (not isinstance(arguments, dict) or
            not isinstance(arguments.get("operation"), str) or not isinstance(arguments.get("backend"), str)):
        raise ActionValidationError("backend.operation permission fields backend/operation must be literal strings, never $ref", "invalid_reference")
    check(arguments, ACTION_SCHEMAS[action_name], action_name, allow_refs)
    if action_name == 'blueprint.state.configure' and not any(references(arguments)):
        seen, timers = set(), set()
        reachable = {arguments['initial_state'].casefold()}
        flags = [name.casefold() for name in arguments.get('initial_flags', [])]
        if 'none' in flags or len(set(flags)) != len(flags):
            raise ActionValidationError('Invalid or duplicate initial flags')
        edges = arguments['transitions']
        for rule in edges:
            source, signal, target = (rule[k].casefold() for k in ('source', 'signal', 'target'))
            if 'none' in {source, signal, target} or 'none' in reachable:
                raise ActionValidationError('None is reserved by Unreal for empty names')
            if (source, signal) in seen:
                raise ActionValidationError('Duplicate source/signal transition')
            seen.add((source, signal))
            if rule.get('delay', 0) > 0:
                if source in timers:
                    raise ActionValidationError('Only one timer per source state')
                timers.add(source)
            for left, right in [('required_flags', 'blocked_flags'), ('set_flags', 'clear_flags')]:
                a, b = ({v.casefold() for v in rule.get(key, [])} for key in (left, right))
                if a & b or 'none' in a | b:
                    raise ActionValidationError('Invalid or conflicting flags')
        while True:
            new = {r['target'].casefold() for r in edges if r['source'].casefold() in reachable} - reachable
            if not new:
                break
            reachable.update(new)
        if any(source not in reachable for source, _ in seen):
            raise ActionValidationError('Unreachable transition source')
    if action_name == "blueprint.edit" and not any(references(arguments)):
        parents = {}
        for operation in arguments["operations"]:
            if operation.get("attach_to"):
                name = operation["component_name"].casefold().removesuffix('_gen_variable')
                parent = operation["attach_to"].casefold().removesuffix('_gen_variable')
                parents[name] = parent
                while parent in parents:
                    if parent == name:
                        raise ActionValidationError("Cyclic component parent chain", "invalid_attachment")
                    parent = parents[parent]
    if action_name == "blueprint.edit" and arguments.get("compile") is False:
        pending = False
        for operation in arguments.get("operations", []):
            if not isinstance(operation, dict):
                continue
            pending |= operation.get("operation") == "add_variable"
            if pending and operation.get("operation") == "set_class_property":
                raise ActionValidationError("Compile new variables before setting defaults", "invalid_arguments")
    if (action_name == 'asset.create' and arguments.get('class', arguments.get('asset_class')) == '/Script/Engine.StaticMesh'
            and not arguments.get('factory') and arguments.get('conflict_mode') != 'reuse'):
        raise ActionValidationError('A bare StaticMesh has no geometry. Use asset.duplicate from an existing mesh '
                                    'or /Engine/BasicShapes primitive, then asset.save.', 'empty_static_mesh')
    if action_name == 'blueprint.inspect' and ('component_name' in arguments or 'depth' in arguments) and 'properties' not in arguments:
        raise ActionValidationError("blueprint.inspect requires properties when selecting a component or depth", "missing_argument")
    if action_name == 'gameplay.verify_startup' and not any(references(arguments)):
        steps = arguments.get('steps', [])
        if play_duration(steps) > 90:
            raise ActionValidationError('Play step durations exceed 90 seconds', 'invalid_arguments')
        released = False
        for i, step in enumerate(steps):
            if step['kind'] == 'invoke_event' and 'accepted' in step and step['event'] != 'SendSignal':
                raise ActionValidationError('Only SendSignal returns an acceptance result')
            if step['kind'] in {'release_pawn', 'repossess_pawn'}:
                if released == (step['kind'] == 'release_pawn'):
                    raise ActionValidationError('Possession steps must alternate starting with release_pawn', 'invalid_arguments')
                released = not released
            elif released and (step['kind'] in {'input_action', 'move_pawn', 'assert_pawn_displacement'}
                               or step.get('target') == 'pawn'):
                raise ActionValidationError('Repossess the released Pawn before using it', 'invalid_arguments')
            if step['kind'] == 'assert_transform_delta' and not any(
                    s['kind'] == 'capture_transform' and s['target'] == step['target'] for s in steps[:i]):
                raise ActionValidationError('Capture the target transform first', 'invalid_arguments')
            if step['kind'] == 'input_action':
                assets = [s['asset'] for s in [step, *step.get('concurrent', [])]]
                if len(set(assets)) != len(assets):
                    raise ActionValidationError('Concurrent input actions must be distinct', 'invalid_arguments')
    if action_name == 'level.create_primitive' and 'material' in arguments and {'color', 'metallic', 'roughness'} & arguments.keys():
        raise ActionValidationError("material cannot be combined with color, metallic or roughness", "invalid_arguments")


def validate_document(document, *, planner=False, expanded=False, _depth=0):
    if _depth > 8:
        raise ActionValidationError("Recipe nesting limit exceeded", "invalid_recipe")
    if not isinstance(document, dict) or not isinstance(document.get("commands"), list):
        raise ActionValidationError("Document must contain a commands array", "invalid_document")
    if document.get("format_version", "1.0") != "1.0":
        raise ActionValidationError("Unsupported format_version", "unsupported_format")
    allowed = {"format_version", "commands", "dry_run", "run_id", "recipes", "auto_save", "auto_save_owned_packages", "viewport_capture"}
    if set(document) - allowed:
        raise ActionValidationError("Unknown document fields: " + ", ".join(sorted(set(document) - allowed)), "invalid_document")
    if "dry_run" in document and not isinstance(document["dry_run"], bool):
        raise ActionValidationError("dry_run must be boolean", "invalid_document")
    if "auto_save" in document and (planner or type(document["auto_save"]) is not bool):
        raise ActionValidationError("auto_save must be a boolean set by the host", "invalid_document")
    if "auto_save_owned_packages" in document:
        if planner or not document.get('auto_save'):
            raise ActionValidationError('Auto-save ownership must be set by the host with auto_save', 'invalid_document')
        check(document['auto_save_owned_packages'], arr(GAME, 0, 2000), 'auto_save_owned_packages', allow_refs=False)
    if 'viewport_capture' in document:
        if planner or document.get('dry_run'):
            raise ActionValidationError('Viewport capture is a host inspection request', 'invalid_document')
        check(document['viewport_capture'], obj({'actor_paths': arr(PATH, 1, 200), 'view': {'const': 1}},
                                               ['actor_paths', 'view']), 'viewport_capture', allow_refs=False)
        if any(c.get('action') != 'level.inspect' for c in document['commands']):
            raise ActionValidationError('Viewport inspection requires level.inspect only', 'invalid_document')
    if planner and document.get("dry_run"):
        raise ActionValidationError("Planner must return an execution plan, not dry_run", "invalid_document")
    if len(document["commands"]) > MAX_COMMANDS:
        raise ActionValidationError("Too many commands; maximum is 200", "too_many_commands")
    commands = document["commands"] if expanded else expand_document_recipes(document)[0]["commands"]
    if len(commands) > MAX_COMMANDS:
        raise ActionValidationError("Too many expanded commands; maximum is 200", "too_many_commands")
    seen = set()
    for command in commands:
        if not isinstance(command, dict):
            raise ActionValidationError("Command must be an object", "invalid_command")
        if set(command) - {"id", "action", "arguments", "depends_on", "condition", "recipe_id", "conflict_mode"}:
            raise ActionValidationError("Unknown command fields", "invalid_command")
        ident, name = command.get("id"), command.get("action")
        if not isinstance(name, str) or name not in ACTION_SCHEMAS:
            raise ActionValidationError("Unsupported action: " + str(name), "unsupported_action")
        if name == "level.delete_actor" and (planner or _depth or len(commands) != 1
                or document.get("recipes") or "recipe_id" in command or "condition" in command):
            raise ActionValidationError("Actor deletion must be a standalone operator command", "approval_required")
        if name == "level.open" and (_depth or len(commands) != 1 or document.get("recipes")
                or any(field in command for field in ("condition", "recipe_id", "conflict_mode"))):
            raise ActionValidationError("Submit level.open as a standalone command", "invalid_arguments")
        if name == "gameplay.verify_startup" and (_depth or len(commands) != 1
                or any(field in command for field in ("condition", "recipe_id", "conflict_mode"))):
            raise ActionValidationError("Submit gameplay.verify_startup as a standalone command", "invalid_arguments")
        if not isinstance(ident, str) or not ident:
            raise ActionValidationError("Command id must be a non-empty string", "invalid_command")
        if ident in seen:
            raise ActionValidationError("Duplicate command id: " + ident, "duplicate_command_id")
        if 'recipe_id' in command:
            check(command['recipe_id'], STR, ident + '.recipe_id', allow_refs=False)
        if 'conflict_mode' in command:
            check(command['conflict_mode'], MODE, ident + '.conflict_mode', allow_refs=False)
        deps = command.get("depends_on", [])
        if not isinstance(deps, list) or any(not isinstance(dep, str) or dep not in seen for dep in deps):
            raise ActionValidationError(ident + ": Dependencies must refer to earlier commands", "invalid_dependencies")
        condition = command.get("condition")
        refs = [] if name in {"recipe.execute", "recipe.validate"} else list(references(command.get("arguments", {})))
        if condition is not None:
            if not isinstance(condition, dict):
                raise ActionValidationError(ident + ": condition must be an object", "invalid_condition")
            if not isinstance(condition.get('ref'), str) or not condition['ref']:
                raise ActionValidationError(ident + ': condition.ref must be a literal non-empty reference string', 'invalid_condition')
            try:
                check(condition, CONDITION_SCHEMA, ident + ".condition")
            except ActionValidationError as exc:
                raise ActionValidationError(str(exc), "invalid_condition") from exc
            if len(set(condition) & {"equals", "not_equals", "exists"}) > 1:
                raise ActionValidationError(ident + ": condition must use one comparison", "invalid_condition")
            refs += [condition["ref"]] + list(references(condition))
        for ref in refs:
            if ref.split(".", 1)[0] not in seen:
                raise ActionValidationError(ident + ": reference must target an earlier command: " + ref, "invalid_reference")
        try:
            validate_arguments(name, command.get("arguments", {}))
        except ActionValidationError as exc:
            raise ActionValidationError(ident + ": " + str(exc), exc.code) from exc
        if name in {"recipe.execute", "recipe.validate"}:
            nested = recipe_commands(command["arguments"]["recipe"])
            validate_document({"commands": nested}, expanded=True, _depth=_depth + 1)
        seen.add(ident)
    if "recipes" in document:
        if not isinstance(document["recipes"], list):
            raise ActionValidationError("recipes must be an array", "invalid_recipe")
        # Templates are expanded and validated by the UE executor's pure preflight.
        for recipe in document["recipes"]:
            if not isinstance(recipe, dict) or not isinstance(recipe.get("commands", []), list):
                raise ActionValidationError("Invalid recipe template", "invalid_recipe")
    if planner and not document["commands"] and not document.get("recipes"):
        raise ActionValidationError("Empty plan cannot fulfill a task", "empty_plan")
    if planner:
        mutations = [c for c in commands if is_mutating(c)]
        if mutations and all(c["action"] in {"project.save", "asset.save"} for c in mutations):
            raise ActionValidationError("Inspection plans must not add save commands", "read_only_save")
    return document


CONFLICT_MODES = {"fail", "reuse", "update"}
TEMPLATE_VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def require(condition, message, code="validation_error"):
    if not condition:
        raise ActionValidationError(message, code)


def conflict_mode(arguments, default="fail"):
    mode = arguments.get("conflict_mode", default)
    require(mode in CONFLICT_MODES, "Invalid conflict_mode: " + str(mode), "invalid_conflict_mode")
    return mode


def substitute_template(value, context):
    if isinstance(value, str):
        exact = TEMPLATE_VARIABLE.fullmatch(value)
        if exact:
            name = exact.group(1)
            require(name in context, "Unknown recipe variable: " + name, "invalid_recipe")
            return context[name]

        def replace(match):
            name = match.group(1)
            require(name in context, "Unknown recipe variable: " + name, "invalid_recipe")
            return str(context[name])

        return TEMPLATE_VARIABLE.sub(replace, value)
    if isinstance(value, list):
        expanded = []
        for item in value:
            item_value = expand_recipe_value(item, context)
            if isinstance(item, dict) and len(item) == 1 and next(iter(item), "") in {
                "$repeat", "$mirror", "$grid"
            }:
                require(isinstance(item_value, list), "Recipe pattern must expand to a list", "invalid_recipe")
                expanded.extend(item_value)
            else:
                expanded.append(item_value)
        return expanded
    if isinstance(value, dict):
        return {key: expand_recipe_value(item, context) for key, item in value.items()}
    return value


def expand_pattern(kind, specification, context):
    require(isinstance(specification, dict), kind + " must be an object", "invalid_recipe")
    require("template" in specification, kind + " requires template", "invalid_recipe")
    template = specification["template"]
    contexts = []

    if kind == "$repeat":
        items = specification.get("items")
        require(isinstance(items, list), "$repeat.items must be an array", "invalid_recipe")
        require(len(items) <= MAX_COMMANDS, "Too many repeat items", "too_many_commands")
        for index, item in enumerate(items):
            require(isinstance(item, dict), "$repeat items must be objects", "invalid_recipe")
            item_context = dict(context)
            item_context.update(item)
            item_context.setdefault("index", index)
            contexts.append(item_context)

    elif kind == "$mirror":
        axis = specification.get("axis")
        item = specification.get("item", {})
        overrides = specification.get("overrides", {})
        require(axis in {"x", "y", "z"}, "$mirror.axis must be x, y, or z", "invalid_recipe")
        require(isinstance(item, dict) and isinstance(overrides, dict), "$mirror item and overrides must be objects", "invalid_recipe")
        require(isinstance(item.get(axis), (int, float)), "$mirror item must contain a numeric axis value", "invalid_recipe")
        original = dict(context)
        original.update(item)
        original["mirror_index"] = 0
        mirrored = dict(original)
        mirrored[axis] = -item[axis]
        mirrored.update(overrides)
        mirrored["mirror_index"] = 1
        contexts.extend((original, mirrored))

    elif kind == "$grid":
        axes = specification.get("axes")
        base = specification.get("base", {})
        require(isinstance(axes, dict) and axes, "$grid.axes must be a non-empty object", "invalid_recipe")
        require(isinstance(base, dict), "$grid.base must be an object", "invalid_recipe")
        axis_names = list(axes)
        axis_values = []
        for name in axis_names:
            values = axes[name]
            require(isinstance(values, list) and values, "$grid axis values must be non-empty arrays", "invalid_recipe")
            axis_values.append(values)
        size = math.prod(len(values) for values in axis_values)
        require(size <= MAX_COMMANDS, "Grid exceeds command limit", "too_many_commands")
        for grid_index, combination in enumerate(product(*axis_values)):
            item_context = dict(context)
            item_context.update(base)
            item_context["index"] = grid_index
            for axis_index, (name, value) in enumerate(zip(axis_names, combination)):
                item_context[name] = value
                item_context[name + "_index"] = axes[name].index(value)
                item_context["axis_{}_index".format(axis_index)] = axes[name].index(value)
            contexts.append(item_context)

    expanded = []
    for item_context in contexts:
        value = expand_recipe_value(template, item_context)
        if isinstance(value, list):
            expanded.extend(value)
        else:
            expanded.append(value)
        require(len(expanded) <= MAX_COMMANDS * 10, "Expanded pattern limit exceeded", "too_many_commands")
    return expanded


def expand_recipe_value(value, context):
    if isinstance(value, dict) and len(value) == 1:
        kind = next(iter(value))
        if kind in {"$repeat", "$mirror", "$grid"}:
            return expand_pattern(kind, value[kind], context)
    return substitute_template(value, context)


def expand_document_recipes(document):
    require(isinstance(document, dict), "Document root must be an object", "invalid_document")
    raw_commands = document.get("commands", [])
    require(isinstance(raw_commands, list), "'commands' must be an array", "invalid_document")
    recipes = document.get("recipes", [])
    require(isinstance(recipes, list), "'recipes' must be an array", "invalid_recipe")
    commands = list(raw_commands)
    summaries = []
    seen_recipe_ids = set()
    for recipe in recipes:
        require(isinstance(recipe, dict), "Recipe must be an object", "invalid_recipe")
        recipe_id = recipe.get("id")
        require(isinstance(recipe_id, str) and recipe_id, "Recipe id must be a non-empty string", "invalid_recipe")
        require(recipe_id not in seen_recipe_ids, "Duplicate recipe id: " + recipe_id, "invalid_recipe")
        seen_recipe_ids.add(recipe_id)
        mode = conflict_mode(recipe)
        expanded = expand_recipe_value(recipe.get("commands", []), {})
        require(isinstance(expanded, list), "Recipe commands must expand to an array", "invalid_recipe")
        command_ids = []
        for command in expanded:
            require(isinstance(command, dict), "Expanded recipe command must be an object", "invalid_recipe")
            command = dict(command)
            command["recipe_id"] = recipe_id
            arguments = dict(command.get("arguments", {}))
            arguments.setdefault("conflict_mode", mode)
            command["arguments"] = arguments
            commands.append(command)
            command_ids.append(command.get("id"))
        summaries.append({"id": recipe_id, "conflict_mode": mode, "commands": command_ids})
    expanded_document = dict(document)
    expanded_document["commands"] = commands
    return expanded_document, summaries


def validate_recipe_parameters(recipe):
    parameters = recipe.get("parameters", {})
    require(isinstance(parameters, dict), "recipe.parameters must be an object", "invalid_recipe")
    schema = recipe.get("parameter_schema", {})
    require(isinstance(schema, dict), "recipe.parameter_schema must be an object", "invalid_recipe")
    required = schema.get("required", [])
    require(isinstance(required, list) and all(isinstance(name, str) for name in required), "parameter_schema.required must be an array of strings", "invalid_recipe")
    missing = [name for name in required if name not in parameters]
    require(not missing, "Missing recipe parameters: " + ", ".join(missing), "invalid_recipe")
    types = schema.get("types", {})
    require(isinstance(types, dict), "parameter_schema.types must be an object", "invalid_recipe")
    for name, expected in types.items():
        require(name in parameters, "Missing recipe parameter: " + name, "invalid_recipe")
        value = parameters[name]
        valid = {"string": isinstance(value, str), "number": isinstance(value, (int, float)) and not isinstance(value, bool), "boolean": isinstance(value, bool), "array": isinstance(value, list), "object": isinstance(value, dict)}.get(expected)
        require(valid is True, "Invalid type for recipe parameter: " + name, "invalid_recipe")
    return parameters


def recipe_commands(recipe):
    validate_recipe_parameters(recipe)
    expanded = expand_recipe_value(recipe.get("commands", []), recipe.get("parameters", {}))
    require(isinstance(expanded, list), "Recipe commands must expand to an array", "invalid_recipe")
    normalized = []
    for command in expanded:
        require(isinstance(command, dict), "Expanded recipe command must be an object", "invalid_recipe")
        normalized.append(dict(command))
    return normalized

import json
import math
import os
import re
import time
import traceback
import types
import uuid
import runpy
from datetime import datetime, timezone
import unreal

try:
    from backend_registry import BackendError, BackendRegistry, register_stock_backends
except ImportError:
    register_stock_backends = None

    class BackendError(RuntimeError):
        def __init__(self, code, message, details=None):
            super().__init__(message)
            self.code, self.details = code, (details or {})

    class BackendRegistry:
        def __init__(self):
            self._adapters = {}

        def capabilities(self):
            return []

        def describe(self, name):
            raise BackendError("backend_not_found", "Unknown backend: " + str(name))

        def invoke(self, name, operation, payload):
            raise BackendError("backend_not_found", "Unknown backend: " + str(name))

        def validate(self, name, payload):
            return self.invoke(name, "validate", payload)

        def inspect(self, name, payload):
            return self.invoke(name, "inspect", payload)

        def mutate(self, name, payload):
            return self.invoke(name, "mutate", payload)

        def diagnostics(self, name, payload):
            return self.invoke(name, "diagnostics", payload)

BACKEND_REGISTRY = BackendRegistry()


SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ACTIONS_FILE = os.path.join(SCRIPT_DIR, "actions.json")
RESULT_FILE = os.path.join(SCRIPT_DIR, "result.json")
# Load the same contract file used by the host CLI, without module-cache drift.
_contract_path = os.path.join(SCRIPT_DIR, "action_contract.py")
if not os.path.isfile(_contract_path):
    _contract_path = os.path.abspath(os.path.join(SCRIPT_DIR, "../../../../unreal_harness/unreal/contracts/action_contract.py"))
_CONTRACT = runpy.run_path(_contract_path)
ActionValidationError = _CONTRACT["ActionValidationError"]
validate_action_arguments = _CONTRACT["validate_arguments"]

HARNESS_VERSION = "0.1.0"
MAX_COMMANDS = 200
CURRENT_CHANGED_OBJECTS = []
GRAPH_NODE_ALIASES = {}
# The recipe transaction owner groups all nested mutating commands.  Nested
# execute_command calls must not open/cancel their own transactions.
ACTIVE_RECIPE_TRANSACTION = None
CONFLICT_MODES = {"fail", "reuse", "update"}
TEMPLATE_VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class HarnessError(RuntimeError):
    def __init__(self, code, message, details=None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


def log(message):
    unreal.log("[AI EXECUTOR] " + str(message))


def log_error(message):
    unreal.log_error("[AI EXECUTOR] " + str(message))


def require(condition, message, code="validation_error"):
    if not condition:
        raise HarnessError(code, message)


def error_record(error, command_id=None, include_traceback=False):
    record = {
        "command_id": command_id,
        "code": getattr(error, "code", "execution_failed"),
        "message": str(error),
    }
    details = getattr(error, "details", None)
    if details:
        record["details"] = details
    if include_traceback:
        record["traceback"] = traceback.format_exc()
    return record


def mark_changed(*values):
    for value in values:
        if value is None:
            continue
        path = value if isinstance(value, str) else object_path(value)
        if path and path not in CURRENT_CHANGED_OBJECTS:
            CURRENT_CHANGED_OBJECTS.append(path)


def merge_changed(target, values):
    for value in values:
        if value not in target:
            target.append(value)


def validate_game_path(path):
    require(isinstance(path, str), "Path must be a string")
    require(path.startswith("/Game"), "Path must start with /Game")
    require(".." not in path, "Path cannot contain '..'")
    return path.rstrip("/")


def validate_read_asset_path(path):
    require(isinstance(path, str) and re.match(r'^/(?:Game|Engine)(?:/|$)', path),
            'Read asset path must start with /Game or /Engine')
    require('..' not in path and '\\' not in path and ':' not in path, 'Invalid read asset path')
    return path.rstrip('/')


def validate_name(name):
    require(isinstance(name, str), "Name must be a string")
    require(
        re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", name) is not None,
        "Invalid Unreal name: " + name,
    )
    return name


def asset_package_path(asset_path):
    return asset_path.split(".")[0]


def make_vector(values, default):
    values = values if values is not None else default
    require(
        isinstance(values, list) and len(values) == 3,
        "Vector must contain exactly three numbers",
    )
    return unreal.Vector(float(values[0]), float(values[1]), float(values[2]))


def make_rotator(values):
    values = values if values is not None else [0.0, 0.0, 0.0]
    require(
        isinstance(values, list) and len(values) == 3,
        "Rotation must contain [pitch, yaw, roll]",
    )
    return unreal.Rotator(
        pitch=float(values[0]), yaw=float(values[1]), roll=float(values[2])
    )


def make_linear_color(values, default):
    values = values if values is not None else default
    require(
        isinstance(values, list) and len(values) in (3, 4),
        "Color must contain [r, g, b] or [r, g, b, a]",
    )
    alpha = float(values[3]) if len(values) == 4 else 1.0
    return unreal.LinearColor(
        float(values[0]), float(values[1]), float(values[2]), alpha
    )
def vector_values(value):
    return [float(value.x), float(value.y), float(value.z)]

def rotator_values(value):
    return [float(value.pitch), float(value.yaw), float(value.roll)]


def load_unreal_class(class_path):
    require(isinstance(class_path, str), "Class path must be a string")
    unreal_class = unreal.load_class(None, class_path)
    require(unreal_class is not None, "Could not load Unreal class: " + class_path)
    return unreal_class


def load_json_file(path):
    require(os.path.isfile(path), "File not found: " + path)
    with open(path, "r", encoding="utf-8-sig") as file:
        return json.load(file)


def save_json_file(path, data):
    temporary_path = path + ".tmp"
    with open(temporary_path, "w", encoding="utf-8") as file:
        json.dump(data, file, ensure_ascii=False, indent=2)
    deadline = time.monotonic() + 1.0
    while True:
        try:
            os.replace(temporary_path, path)
            return
        except PermissionError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            time.sleep(min(0.025, remaining))


conflict_mode = _CONTRACT["conflict_mode"]
expand_document_recipes = _CONTRACT["expand_document_recipes"]


RESULT_CONTEXT = {}


def resolve_result_reference(value):
    if isinstance(value, dict) and set(value) == {"$ref"}:
        reference = value["$ref"]
        require(isinstance(reference, str) and reference, "$ref must be a non-empty string", "invalid_reference")
        parts = reference.split(".")
        command_id = parts.pop(0)
        require(command_id in RESULT_CONTEXT, "Unknown result reference: " + command_id, "invalid_reference")
        current = RESULT_CONTEXT[command_id]
        for part in parts:
            require(isinstance(current, dict) and part in current, "Missing result reference path: " + reference, "invalid_reference")
            current = current[part]
        return current
    if isinstance(value, list):
        return [resolve_result_reference(item) for item in value]
    if isinstance(value, dict):
        return {key: resolve_result_reference(item) for key, item in value.items()}
    return value


def evaluate_condition(condition):
    require(isinstance(condition, dict), "condition must be an object", "invalid_condition")
    require(set(condition).issubset({"ref", "equals", "not_equals", "exists"}), "Unsupported condition fields", "invalid_condition")
    reference = condition.get("ref")
    require(isinstance(reference, str) and reference, "condition.ref is required", "invalid_condition")
    value = resolve_result_reference({"$ref": reference})
    if "equals" in condition:
        return value == resolve_result_reference(condition["equals"])
    if "not_equals" in condition:
        return value != resolve_result_reference(condition["not_equals"])
    if "exists" in condition:
        return bool(value) is bool(condition["exists"])
    return bool(value)


recipe_commands = _CONTRACT["recipe_commands"]

def recipe_references(value):
    if isinstance(value, dict) and set(value) == {"$ref"}:
        reference = value["$ref"]
        require(isinstance(reference, str) and reference, "$ref must be a non-empty string", "invalid_reference")
        yield reference
        return
    if isinstance(value, dict):
        for item in value.values():
            for reference in recipe_references(item):
                yield reference
    elif isinstance(value, list):
        for item in value:
            for reference in recipe_references(item):
                yield reference




def validate_recipe_commands(commands):
    validate_document({"format_version": "1.0", "commands": commands})
    return commands


def execute_recipe_validate(arguments):
    recipe = arguments.get("recipe")
    require(isinstance(recipe, dict), "recipe is required", "invalid_recipe")
    expanded = recipe_commands(recipe)
    validate_recipe_commands(expanded)
    return {"valid": True, "command_count": len(expanded), "commands": expanded}


def execute_recipe_execute(arguments):
    global ACTIVE_RECIPE_TRANSACTION, CURRENT_CHANGED_OBJECTS
    recipe = arguments.get("recipe")
    require(isinstance(recipe, dict), "recipe is required", "invalid_recipe")
    expanded = recipe_commands(recipe)
    validate_recipe_commands(expanded)
    results = []
    changed_objects = []
    recipe_id = recipe.get("id", "<anonymous>")
    owner = ACTIVE_RECIPE_TRANSACTION is None
    transaction = None
    if owner:
        transaction = unreal.ScopedEditorTransaction("Codex: recipe " + str(recipe_id))
        ACTIVE_RECIPE_TRANSACTION = transaction
    try:
        for command in expanded:
            try:
                command_result = execute_command(command)
            except Exception as error:
                # Keep successful nested command envelopes (including their
                # changed_objects) while making the failed recipe atomic.
                failure = HarnessError(
                    "recipe_command_failed",
                    "Recipe {} failed at command {}: {}".format(
                        recipe_id, command.get("id", "<missing id>"), str(error)
                    ),
                    {
                        "recipe_id": recipe_id,
                        "command_id": command.get("id"),
                        "action": command.get("action"),
                        "command_error_code": getattr(error, "code", "execution_failed"),
                        "commands": results,
                    },
                )
                # A cancelled transaction has no aggregate changed objects.
                CURRENT_CHANGED_OBJECTS = []
                raise failure
            results.append(command_result)
            merge_changed(changed_objects, command_result.get("changed_objects", []))
        mark_changed(*changed_objects)
        return {"executed": True, "command_count": len(results), "commands": results, "changed_objects": changed_objects}
    except Exception:
        if owner:
            transaction.cancel()
        raise
    finally:
        if owner:
            ACTIVE_RECIPE_TRANSACTION = None
            del transaction


def object_path(value):
    return value.get_path_name() if value is not None else None


def execute_create_folder(arguments):
    path = validate_game_path(arguments["path"])
    if unreal.EditorAssetLibrary.does_directory_exist(path):
        mode = conflict_mode(arguments, "reuse")
        require(mode != "fail", "Directory already exists: " + path, "conflict")
        return {"created": False, "reused": True, "path": path}
    success = unreal.EditorAssetLibrary.make_directory(path)
    require(success, "Could not create directory: " + path)
    mark_changed(path)
    return {"created": True, "path": path}


def execute_list_content(arguments):
    path = validate_game_path(arguments.get("path", "/Game"))
    recursive = bool(arguments.get("recursive", True))
    limit = int(arguments.get("limit", 200))
    require(1 <= limit <= 2000, "limit must be between 1 and 2000")
    assets = [str(asset) for asset in unreal.EditorAssetLibrary.list_assets(path, recursive, False)]
    query = str(arguments.get("query", "")).lower().strip()
    if query:
        assets = [asset for asset in assets if query in str(asset).lower()]
    total = len(assets)
    return {"path": path, "directory_exists": unreal.EditorAssetLibrary.does_directory_exist(path),
            "total": total, "truncated": total > limit, "assets": assets[:limit]}


def package_file_exists(path):
    if not path.startswith("/Game/") or "\\" in path or ":" in path:
        return False
    content_root = os.path.abspath(os.path.join(SCRIPT_DIR, ".."))
    for extension in (".uasset", ".umap"):
        candidate = os.path.abspath(os.path.join(content_root, path[len("/Game/"):] + extension))
        try:
            if os.path.commonpath([content_root, candidate]) == content_root and os.path.isfile(candidate):
                return True
        except ValueError:
            continue
    return False


def static_mesh_geometry(asset):
    if not isinstance(asset, unreal.StaticMesh):
        return {}
    # Editor subsystems may be unavailable in the independent Python commandlet.
    count = asset.get_num_lods()
    return {"lod_count": count, "lod0_vertices": asset.get_num_vertices(0) if count > 0 else 0,
            "lod0_triangles": asset.get_num_triangles(0) if count > 0 else 0}


def execute_inspect_asset(arguments):
    path = validate_read_asset_path(asset_package_path(arguments["asset"]))
    asset = unreal.load_asset(path)
    require(asset is not None, "Asset not found: " + path)
    asset_data = unreal.EditorAssetLibrary.find_asset_data(path)
    return {
        **static_mesh_geometry(asset),
        "path": object_path(asset),
        "name": asset.get_name(),
        "class": asset.get_class().get_path_name(),
        "package": asset.get_outermost().get_path_name(),
        "asset_class": str(asset_data.asset_class_path) if asset_data else None,
        "exists_on_disk": package_file_exists(path) if path.startswith('/Game/') else None,
    }

def load_reflected_object(path):
    require(isinstance(path, str) and path, "object must be a non-empty path")
    require(path.startswith(("/Game/", "/Script/", "/Temp/")), "Object path must start with /Game, /Script, or /Temp")
    value = unreal.load_object(None, path)
    require(value is not None, "Object not found: " + path, "object_not_found")
    require(hasattr(value, "get_class"), "Resolved value is not a UObject", "invalid_object")
    return value


def reflected_property_discovery(value):
    getter = getattr(value, "get_editor_property_names", None)
    if callable(getter):
        try:
            return sorted(set(str(name) for name in getter())), 'editor_property_names', True
        except Exception:
            pass
    # Generated UE Python classes document editor-only properties that need
    # not appear in dir(). Include inherited properties and validate each
    # candidate through the actual reflection reader before advertising it.
    candidates = set(dir(value))
    for cls in type(value).__mro__:
        documentation = cls.__dict__.get('__doc__') or ''
        if '**Editor Properties:**' in documentation:
            section = documentation.split('**Editor Properties:**', 1)[1]
            candidates.update(re.findall(r'(?m)^\s*-\s+``([A-Za-z_]\w*)``', section))
    reader = getattr(value, 'get_editor_property', None)
    names = []
    if callable(reader):
        for name in sorted(candidates):
            if name.startswith('_'):
                continue
            try:
                reader(name)
                names.append(name)
            except Exception:
                continue
    return names, 'python_documentation_and_readback', False


def reflected_struct_instance(value):
    """Resolve a ScriptStruct to its generated Python value wrapper for reads."""
    wrapper = unreal.get_type_from_struct(value)
    require(wrapper is not None, 'No Python wrapper for ' + object_path(value), 'struct_discovery_unavailable')
    try:
        instance = wrapper()
    except Exception as error:
        raise HarnessError('struct_discovery_unavailable', 'Cannot instantiate reflected struct defaults') from error
    require(instance.static_struct().get_path_name() == value.get_path_name(),
            'Python wrapper does not match the requested struct', 'struct_discovery_unavailable')
    return instance


def reflected_property_names(value):
    return reflected_property_discovery(value)[0]

def reflected_property_metadata(value, name):
    bridge = getattr(unreal, "UnrealCodexGraphLibrary", None)
    describe = getattr(bridge, "describe_property", None) if bridge is not None else None
    if describe is not None:
        raw = describe(value, name)
        if isinstance(raw, str):
            metadata = json.loads(raw)
            require(not metadata.get("error"), "Cannot resolve property: " + name, "property_not_found")
            return metadata
    getter = getattr(value, "get_editor_property_metadata", None)
    if getter is None:
        return {}
    try:
        metadata = getter(name)
    except Exception:
        return {}
    return dict(metadata) if isinstance(metadata, dict) else {}


def validate_property_write(value, name, new_value):
    metadata = reflected_property_metadata(value, name)
    flags = {str(flag).lower() for flag in metadata.get("flags", [])}
    blocked = flags.intersection({"readonly", "editconst", "transient", "deprecated"})
    require(not blocked, "Property is not writable: {} ({})".format(name, ", ".join(sorted(blocked))), "property_not_writable")
    expected = metadata.get("type")
    if expected == "bool":
        require(isinstance(new_value, bool), "Property requires a boolean: " + name, "property_type_mismatch")
    elif expected == "number":
        require(isinstance(new_value, (int, float)) and not isinstance(new_value, bool), "Property requires a number: " + name, "property_type_mismatch")
    elif expected == "string":
        require(isinstance(new_value, str), "Property requires a string: " + name, "property_type_mismatch")
    elif expected == "array":
        require(isinstance(new_value, list), "Property requires an array: " + name, "property_type_mismatch")
    elif expected == "set":
        require(isinstance(new_value, list) and len(new_value) == len({repr(item) for item in new_value}), "Property requires unique array values: " + name, "property_type_mismatch")
    elif expected == "map":
        require(isinstance(new_value, dict), "Property requires an object map: " + name, "property_type_mismatch")
    elif expected == "enum":
        member = new_value.get("name") if isinstance(new_value, dict) and new_value.get("$type") == "enum" else new_value
        allowed = metadata.get("values")
        require(isinstance(member, str), "Property requires an enum member: " + name, "property_type_mismatch")
        if isinstance(allowed, list):
            require(member in allowed, "Unknown enum member for property {}: {}".format(name, member), "enum_value_invalid")
    elif expected in {"object", "class"}:
        require(new_value is not None, "Property requires a non-null {} reference: {}".format(expected, name), "property_type_mismatch")
        class_value = new_value.get_class() if expected == "object" and hasattr(new_value, "get_class") else new_value
        actual_class = class_value.get_path_name() if hasattr(class_value, "get_path_name") else None
        require(actual_class is not None, "Property requires a typed {} reference: {}".format(expected, name), "property_type_mismatch")
        allowed_class = metadata.get("class")
        if allowed_class:
            require(actual_class == allowed_class or actual_class.startswith(allowed_class + "/"), "Reference class is incompatible for property: " + name, "reference_type_mismatch")
    elif expected == "struct":
        require(isinstance(new_value, dict), "Property requires a struct object: " + name, "property_type_mismatch")
        fields = metadata.get("fields")
        if isinstance(fields, list):
            unknown = set(new_value) - set(fields)
            required = set(metadata.get("required", [])) - set(new_value)
            require(not unknown, "Unknown struct fields: " + ", ".join(sorted(unknown)), "struct_field_invalid")
            require(not required, "Missing struct fields: " + ", ".join(sorted(required)), "struct_field_invalid")


def serialize_reflected_value(value, depth=0, max_depth=4):
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if depth >= max_depth:
        return {"$truncated": True}
    if isinstance(value, (list, tuple)):
        return [serialize_reflected_value(item, depth + 1, max_depth) for item in value]
    if type(value).__name__ == "Array":
        try:
            return [serialize_reflected_value(value[index], depth + 1, max_depth) for index in range(len(value))]
        except Exception:
            return str(value)
    if isinstance(value, dict):
        return {str(key): serialize_reflected_value(item, depth + 1, max_depth) for key, item in value.items()}
    struct_base = getattr(unreal, 'StructBase', None)
    if struct_base is not None and isinstance(value, struct_base):
        names, _, _ = reflected_property_discovery(value)
        fields = {}
        for name in names:
            try:
                fields[name] = serialize_reflected_value(value.get_editor_property(name), depth + 1, max_depth)
            except Exception as error:
                raise HarnessError('property_read_failed', 'Could not serialize struct property: ' + name) from error
        return fields
    try:
        path = object_path(value)
    except Exception:
        path = None
    if path:
        return {"$type": "object", "path": path}
    fields = {}
    field_names = (
        "x", "y", "z", "pitch", "yaw", "roll", "r", "g", "b", "a",
        "action", "key", "triggers", "modifiers", "key_name",
    )
    getter = getattr(value, "get_editor_property", None)
    for name in field_names:
        try:
            if getter is not None:
                fields[name] = serialize_reflected_value(getter(name), depth + 1, max_depth)
            elif hasattr(value, name):
                fields[name] = serialize_reflected_value(getattr(value, name), depth + 1, max_depth)
        except Exception:
            continue
    return fields if fields else str(value)


FUNCTION_POLICIES = {
    "/Script/EnhancedInput.InputMappingContext": {
        "MapKey": {
            "parameters": {
                "action": {"type": "object", "class": "/Script/EnhancedInput.InputAction"},
                "to_key": {"type": "struct", "class": "Key"},
            },
            "returns": [
                {"name": "action", "type": "object", "class": "/Script/EnhancedInput.InputAction"},
                {"name": "key", "type": "struct", "class": "Key"},
                {"name": "triggers", "type": "array"},
                {"name": "modifiers", "type": "array"},
            ],
            "metadata": {"editor_safe": True, "mutates": True,
                         "readback": {"action": "object.inspect",
                                      "arguments": {"properties": ["default_key_mappings"], "depth": 7},
                                      "path": "properties.default_key_mappings.mappings",
                                      "operator": "contains", "fields": ["action.path", "key.key_name"]}},
        },
    },
}

FORBIDDEN_FUNCTION_NAMES = {
    "process_event", "exec", "call_function", "load", "save", "delete",
    "rename", "duplicate", "destroy", "quit", "exit",
}


def function_policy(value, function_name):
    class_path = value.get_class().get_path_name()
    class_policy = FUNCTION_POLICIES.get(class_path, {})
    policy = class_policy.get(function_name)
    if function_name in FORBIDDEN_FUNCTION_NAMES or policy is None:
        raise HarnessError(
            "function_not_allowed",
            "Function is not allowed: {}.{}".format(class_path, function_name),
        )
    return class_path, policy


def make_function_argument(specification, value):
    expected = specification.get("type")
    if expected == "struct":
        if isinstance(value, dict) and value.get("$type") == "struct":
            require(
                set(value) <= {"$type", "class", "value"},
                "Typed struct has unknown fields",
                "invalid_typed_value",
            )
            struct_name = value.get("class") or specification.get("class")
            require(struct_name == specification.get("class"), "Unexpected struct type", "function_argument_invalid")
            value = value.get("value")
        else:
            struct_name = specification.get("class")
        value = decode_property_value(value)
        require(isinstance(value, dict), "Function argument requires a struct object", "function_argument_invalid")
        constructor = getattr(unreal, struct_name, None) if struct_name else None
        require(constructor is not None and callable(constructor), "Struct API is unavailable: " + str(struct_name), "function_argument_invalid")
        try:
            return constructor(**value)
        except Exception:
            try:
                instance = constructor()
                for field_name, field_value in value.items():
                    if hasattr(instance, "set_editor_property"):
                        instance.set_editor_property(field_name, field_value)
                    else:
                        setattr(instance, field_name, field_value)
                return instance
            except Exception:
                try:
                    if set(value) == {"key_name"}:
                        return constructor(value["key_name"])
                except Exception:
                    pass
                raise HarnessError("function_argument_invalid", "Could not construct struct argument")
    value = decode_property_value(value)
    if expected == "object":
        if isinstance(value, dict) and value.get("$type") == "object":
            value = load_reflected_object(value.get("path"))
        require(hasattr(value, "get_class"), "Function argument requires a UObject", "function_argument_invalid")
        expected_class = specification.get("class")
        if expected_class:
            actual_class = value.get_class().get_path_name()
            require(
                actual_class == expected_class,
                "Function argument class mismatch: {}".format(actual_class),
                "function_argument_invalid",
            )
    elif expected == "enum":
        require(isinstance(value, str), "Function argument requires an enum name", "function_argument_invalid")
    elif expected == "array":
        require(isinstance(value, list), "Function argument requires an array", "function_argument_invalid")
    return value


def execute_object_describe_functions(arguments):
    value = load_reflected_object(arguments.get("object"))
    if isinstance(value, getattr(unreal, 'Class', ())):
        value = unreal.get_default_object(value)
    class_path = value.get_class().get_path_name()
    policies = FUNCTION_POLICIES.get(class_path, {})
    limit = arguments.get("limit", 200)
    require(isinstance(limit, int) and not isinstance(limit, bool) and 1 <= limit <= 2000,
            "limit must be an integer between 1 and 2000")
    functions = []
    for name in sorted(policies):
        policy = policies[name]
        functions.append({
            "name": name,
            "owner_class": class_path,
            "parameters": [
                {"name": parameter, **specification}
                for parameter, specification in policy.get("parameters", {}).items()
            ],
            "returns": list(policy.get("returns", [])),
            "metadata": dict(policy.get("metadata", {})),
        })
    return {
        "object": object_path(value),
        "class": class_path,
        "functions": functions[:limit],
        "truncated": len(functions) > limit,
    }


def execute_object_call(arguments):
    path = arguments.get("object")
    value = load_reflected_object(path)
    function_name = arguments.get("function")
    require(isinstance(function_name, str) and function_name, "function must be a non-empty string")
    _, policy = function_policy(value, function_name)
    supplied = arguments.get("arguments", {})
    require(isinstance(supplied, dict), "arguments must be an object", "function_argument_invalid")
    specifications = policy.get("parameters", {})
    unknown = set(supplied) - set(specifications)
    require(not unknown, "Unknown function arguments: " + ", ".join(sorted(unknown)), "function_argument_invalid")
    missing = set(specifications) - set(supplied)
    require(not missing, "Missing function arguments: " + ", ".join(sorted(missing)), "function_argument_invalid")
    decoded = {
        name: make_function_argument(specifications[name], supplied[name])
        for name in specifications
    }
    value.modify() if policy.get("metadata", {}).get("mutates") and hasattr(value, "modify") else None
    try:
        result = value.call_method(function_name, kwargs=decoded)
    except HarnessError:
        raise
    except Exception as error:
        raise HarnessError("function_call_failed", "Function call failed: {}".format(function_name)) from error
    if policy.get("metadata", {}).get("mutates"):
        mark_changed(path)
    return {
        "object": object_path(value) or path,
        "function": function_name,
        "return": serialize_reflected_value(result),
    }
def execute_object_describe(arguments):
    value = load_reflected_object(arguments.get("object"))
    struct_type = getattr(unreal, 'ScriptStruct', None)
    struct_path = None
    if struct_type is not None and isinstance(value, struct_type):
        struct_path = object_path(value)
        value = reflected_struct_instance(value)
    class_type = getattr(unreal, 'Class', None)
    if class_type is not None and isinstance(value, class_type):
        value = unreal.get_default_object(value)
    class_object = value.static_struct() if struct_path else value.get_class()
    names, source, complete = reflected_property_discovery(value)
    require(names or complete,
            'No readable properties could be discovered for ' + (struct_path or object_path(value)),
            'property_discovery_unavailable')
    query = arguments.get("query", "").casefold()
    names = [name for name in names if query in name.casefold()]
    offset = min(arguments.get("offset", 0), len(names))
    limit = int(arguments.get("limit", 200))
    require(1 <= limit <= 2000, "limit must be between 1 and 2000")
    return {
        "object": struct_path or object_path(value),
        "class": class_object.get_path_name(),
        "properties": [{"name": name} for name in names[offset:offset + limit]],
        "offset": offset, "total": len(names), "has_more": offset + limit < len(names),
        "truncated": offset > 0 or len(names) > limit,
        "discovery_available": True,
        "discovery_source": source,
        "discovery_complete": complete and not query and offset == 0 and len(names) <= limit,
        **({'type_kind': 'struct'} if struct_path else {}),
    }


def reflected_property_available(value, name, available=None):
    if available and name in available:
        return True
    try:
        value.get_editor_property(name)
    except Exception:
        return False
    return True


def execute_object_inspect(arguments):
    value = load_reflected_object(arguments.get("object"))
    struct_type = getattr(unreal, 'ScriptStruct', None)
    if struct_type is not None and isinstance(value, struct_type):
        path = object_path(value)
        instance = reflected_struct_instance(value)
        result = inspect_property_values(instance, arguments)
        return dict(result, object=path, type_kind='struct')
    class_type = getattr(unreal, 'Class', None)
    if class_type is not None and isinstance(value, class_type):
        value = unreal.get_default_object(value)
    return inspect_property_values(value, arguments)


def inspect_property_values(value, arguments):
    properties = arguments.get("properties", [])
    require(isinstance(properties, list) and properties, "properties must be a non-empty array")
    depth = int(arguments.get("depth", 2))
    require(0 <= depth <= 8, "depth must be between 0 and 8")
    result = {}
    for name in properties:
        require(isinstance(name, str) and name, "property names must be non-empty strings")
        require(reflected_property_available(value, name), "Unknown property: " + name, "property_not_found")
        try:
            result[name] = serialize_reflected_value(value.get_editor_property(name), 0, depth)
        except Exception as error:
            raise HarnessError("property_read_failed", "Could not read property: {}".format(name)) from error
    struct_base = getattr(unreal, 'StructBase', None)
    is_struct = struct_base is not None and isinstance(value, struct_base)
    identity = value.static_struct().get_path_name() if is_struct else object_path(value)
    class_path = identity if is_struct else value.get_class().get_path_name()
    return {"object": identity, "class": class_path, "properties": result, "depth": depth}


def execute_object_set(arguments):
    path = arguments.get("object")
    value = load_reflected_object(path)
    properties = arguments.get("properties")
    require(isinstance(properties, dict) and properties, "properties must be a non-empty object")
    available = set(reflected_property_names(value))
    decoded = {}
    for name, new_value in properties.items():
        require(reflected_property_available(value, name, available), "Unknown property: " + name, "property_not_found")
        require(not name.startswith("_"), "Private properties are not writable", "property_not_writable")
        decoded[name] = decode_property_value(new_value)
        validate_property_write(value, name, decoded[name])
    value.modify() if hasattr(value, "modify") else None
    changed = []
    for name, new_value in decoded.items():
        try:
            value.set_editor_property(name, new_value)
        except Exception as error:
            raise HarnessError("property_write_failed", "Could not write property: {}".format(name)) from error
        changed.append(name)
    mark_changed(path)
    return {"object": object_path(value) or path, "changed_properties": changed}
def asset_registry():
    helpers = getattr(unreal, "AssetRegistryHelpers", None)
    require(helpers is not None, "AssetRegistryHelpers is unavailable", "api_unavailable")
    registry = helpers.get_asset_registry()
    require(registry is not None, "Asset registry is unavailable", "api_unavailable")
    return registry



def asset_data_path(data):
    package_name = str(getattr(data, "package_name", ""))
    asset_name = str(getattr(data, "asset_name", ""))
    return package_name + "." + asset_name if asset_name else package_name


def execute_asset_search(arguments):
    path = validate_read_asset_path(arguments.get("path", "/Game"))
    query = arguments.get("query", "")
    require(isinstance(query, str), "query must be a string")
    class_name = arguments.get("class")
    require(class_name is None or isinstance(class_name, str), "class must be a string")
    blueprint_parent = arguments.get("blueprint_parent")
    limit = arguments.get("limit", 200)
    offset = arguments.get("offset", 0)
    require(isinstance(limit, int) and not isinstance(limit, bool) and 1 <= limit <= 2000,
            "limit must be an integer between 1 and 2000")
    require(isinstance(offset, int) and not isinstance(offset, bool) and 0 <= offset <= 1000000,
            "offset must be an integer between 0 and 1000000")
    registry = asset_registry()
    filter_type = getattr(unreal, "ARFilter", None)
    require(filter_type is not None, "ARFilter is unavailable", "api_unavailable")
    if blueprint_parent:
        find_blueprints = getattr(unreal.AssetRegistryHelpers, "get_blueprint_assets", None)
        require(find_blueprints is not None, "Blueprint asset search is unavailable", "api_unavailable")
        package, parent_name = blueprint_parent.rsplit(".", 1)
        ar_filter = filter_type(package_paths=[path], recursive_paths=arguments.get("recursive", True),
                                class_paths=[unreal.TopLevelAssetPath(package, parent_name)], recursive_classes=True)
        candidates = sorted(find_blueprints(ar_filter) or (), key=asset_data_path)
    else:
        candidates = search_asset_registry(registry, filter_type, path, arguments.get("recursive", True), class_name)
    records = []
    total = 0
    page_end = offset + limit
    query = query.lower()
    short_class = class_name.rsplit("/", 1)[-1].rsplit(".", 1)[-1] if class_name else None
    for data in candidates:
        record_path = asset_data_path(data)
        if query not in record_path.lower():
            continue
        class_path = getattr(data, "asset_class_path", None)
        if class_path is not None and hasattr(class_path, "asset_name"):
            asset_class = f"{class_path.package_name}.{class_path.asset_name}"
        else:
            asset_class = str(class_path or getattr(data, "asset_class", ""))
        if blueprint_parent and short_class and asset_class.rsplit(".", 1)[-1].casefold() != short_class.casefold():
            continue
        if offset <= total < page_end:
            records.append({
                "path": record_path,
                "package": str(getattr(data, "package_name", "")),
                "name": str(getattr(data, "asset_name", "")),
                "class": asset_class,
            })
        total += 1
    return {
        "path": path,
        "offset": offset,
        "limit": limit,
        "total": total,
        "has_more": offset + len(records) < total,
        "truncated": offset + len(records) < total,
        "assets": records,
    }


def search_asset_registry(registry, filter_type, path, recursive, class_name):
    try:
        filter_kwargs = {
            "package_paths": [path],
            "recursive_paths": recursive,
        }
        if class_name:
            filter_kwargs["class_names"] = [class_name.rsplit("/", 1)[-1].rsplit(".", 1)[-1]]
        ar_filter = filter_type(**filter_kwargs)
    except Exception:
        ar_filter = filter_type()
        ar_filter.package_paths = [path]
        ar_filter.recursive_paths = recursive
        if class_name:
            ar_filter.class_names = [class_name.rsplit("/", 1)[-1].rsplit(".", 1)[-1]]
    return registry.get_assets(ar_filter) or ()


def execute_asset_describe_types(arguments):
    limit = arguments.get("limit", 200)
    offset = arguments.get("offset", 0)
    require(isinstance(limit, int) and not isinstance(limit, bool) and 1 <= limit <= 2000,
            "limit must be an integer between 1 and 2000")
    require(isinstance(offset, int) and not isinstance(offset, bool) and 0 <= offset <= 1000000,
            "offset must be an integer between 0 and 1000000")
    registry = asset_registry()
    get_derived = getattr(registry, "get_derived_class_names", None)
    require(get_derived is not None, "AssetRegistry class discovery is unavailable", "api_unavailable")
    try:
        classes = []
        path_type = getattr(unreal, "TopLevelAssetPath", None)
        bases = [path_type("/Script/CoreUObject", base) for base in ("Object", "UObject")] if path_type else ["Object", "UObject"]
        for base in bases:
            derived = get_derived([base], set())
            classes.extend(f"{name.package_name}.{name.asset_name}" if hasattr(name, "asset_name")
                           and hasattr(name, "package_name") else str(name) for name in derived)
        classes = sorted(set(classes))
    except Exception as error:
        raise HarnessError("catalog_query_failed", "Could not query asset classes") from error
    helpers = getattr(unreal, "AssetToolsHelpers", None)
    require(helpers is not None, "Asset tools are unavailable", "api_unavailable")
    try:
        tools = helpers.get_asset_tools()
        require(tools is not None, "Asset tools are unavailable", "api_unavailable")
        factories = []
        for name in dir(unreal):
            if not name.endswith("Factory") and not name.endswith("FactoryNew"):
                continue
            factory_type = getattr(unreal, name, None)
            try:
                factory_class = factory_type.static_class()
                cdo = unreal.get_default_object(factory_type)
                supported = cdo.get_editor_property("supported_class")
                factories.append({
                    "class": supported.get_path_name() if supported else None,
                    "factory": factory_class.get_path_name(),
                })
            except Exception:
                continue
        require(factories, "No asset factories are exposed", "catalog_query_failed")
    except HarnessError:
        raise
    except Exception as error:
        raise HarnessError("catalog_query_failed", "Could not query asset factories") from error
    terms = arguments.get("query", "").casefold().split()
    if terms:
        classes = [path for path in classes if any(term in path.casefold() for term in terms)]
        factories = [row for row in factories if any(term in row["factory"].casefold()
                     or term in (row["class"] or "").casefold() for term in terms)]
    factory_offset = min(offset, len(factories))
    class_offset = min(offset, len(classes))
    return {
        "classes": classes[class_offset:class_offset + limit],
        "classes_total": len(classes),
        "classes_offset": class_offset,
        "classes_has_more": class_offset + limit < len(classes),
        "factories": factories[factory_offset:factory_offset + limit],
        "factories_total": len(factories),
        "factories_offset": factory_offset,
        "factories_has_more": factory_offset + limit < len(factories),
        "limit": limit,
    }

def load_asset_creation_class(path, label):
    """Load only reflected UE classes allowed for asset creation."""
    require(isinstance(path, str) and path, label + " must be a non-empty class path")
    require(
        path.startswith(("/Script/", "/Engine/")),
        label + " must use an approved Unreal path: " + path,
        "invalid_asset_class",
    )
    value = unreal.load_class(None, path)
    require(value is not None, "Could not load " + label + ": " + path, "asset_class_not_found")
    return value


def execute_asset_create(arguments):
    folder = validate_game_path(arguments.get("folder"))
    name = validate_name(arguments.get("name"))
    asset_path = folder + "/" + name
    mode = conflict_mode(arguments)
    class_path = arguments.get("class", arguments.get("asset_class"))
    factory_path = arguments.get("factory")
    require(class_path is not None or factory_path is not None,
            "asset.create requires class or factory", "invalid_asset_create")
    require(class_path is None or isinstance(class_path, str),
            "class must be a string", "invalid_asset_create")
    require(factory_path is None or isinstance(factory_path, str),
            "factory must be a string", "invalid_asset_create")

    # Resolve all requested reflected types before touching folders or assets.
    asset_class = load_asset_creation_class(class_path, "class") if class_path else None
    factory = None
    if factory_path:
        factory_class = load_asset_creation_class(factory_path, "factory")
        try:
            factory = unreal.new_object(factory_class)
        except Exception as error:
            raise HarnessError("invalid_asset_factory", "Could not instantiate factory: " + factory_path) from error

    exists = unreal.EditorAssetLibrary.does_asset_exist(asset_path)
    if arguments.get("replace_existing", False):
        raise HarnessError("replacement_disabled", "Automatic replacement is disabled for safety: " + asset_path)
    if exists:
        require(mode == "reuse", "Asset already exists: " + asset_path, "conflict")
        asset = unreal.load_asset(asset_path)
        require(asset is not None, "Could not load existing asset: " + asset_path, "asset_not_found")
        actual_class = asset.get_class().get_path_name()
        if class_path:
            require(actual_class == class_path,
                    "Existing asset class does not match requested class: " + asset_path,
                    "type_mismatch")
        if actual_class == "/Script/Engine.StaticMesh":
            require(static_mesh_geometry(asset)["lod0_triangles"] > 0,
                    "Static mesh has no LOD0 geometry: " + asset_path, "empty_static_mesh")
        result_path = object_path(asset) or asset_path + "." + name
        return {"path": result_path, "asset_path": result_path, "name": name,
                "class": actual_class, "created": False, "reused": True}

    require(class_path != "/Script/Engine.StaticMesh" or factory is not None,
            "A bare StaticMesh has no geometry. Use asset.duplicate with an existing mesh or an "
            "/Engine/BasicShapes primitive, then asset.save.", "empty_static_mesh")
    if not unreal.EditorAssetLibrary.does_directory_exist(folder):
        require(unreal.EditorAssetLibrary.make_directory(folder),
                "Could not create directory: " + folder)
    tools_helpers = getattr(unreal, "AssetToolsHelpers", None)
    require(tools_helpers is not None, "Asset tools are unavailable", "api_unavailable")
    tools = tools_helpers.get_asset_tools()
    asset = tools.create_asset(name, folder, asset_class, factory)
    require(asset is not None, "Could not create asset: " + asset_path)
    result_path = object_path(asset) or asset_path + "." + name
    mark_changed(asset)
    actual_class = asset.get_class().get_path_name() if hasattr(asset, "get_class") else class_path
    return {"path": result_path, "asset_path": result_path, "name": name,
            "class": actual_class, "created": True, "reused": False}


def execute_asset_duplicate(arguments):
    raw_source = arguments.get("source", "")
    source = asset_package_path(raw_source)
    if raw_source not in _CONTRACT['PRIMITIVE_SOURCES']:
        validate_game_path(source)
    destination = validate_game_path(asset_package_path(arguments.get("destination", "")))
    require(source != destination, "Source and destination must differ")
    require(unreal.EditorAssetLibrary.does_asset_exist(source), "Source asset not found: " + source)
    require(not unreal.EditorAssetLibrary.does_asset_exist(destination), "Destination already exists: " + destination, "conflict")
    original = unreal.load_asset(source)
    require(original is not None, "Could not load source: " + source)
    geometry = static_mesh_geometry(original)
    if geometry:
        require(geometry["lod0_triangles"] > 0,
                "Static mesh has no LOD0 geometry: " + source, "empty_static_mesh")
    duplicate = unreal.EditorAssetLibrary.duplicate_asset(source, destination)
    require(duplicate is not None, "Could not duplicate asset: " + source)
    mark_changed(object_path(duplicate) or destination)
    return {"source": source, "asset_path": object_path(duplicate) or destination, "replaced": False, **geometry}


def execute_asset_save(arguments):
    assets = arguments.get("assets", arguments.get("asset_paths", []))
    packages = arguments.get("packages", arguments.get("package_paths", []))
    require(isinstance(assets, list) and isinstance(packages, list), "assets and packages must be arrays")
    require(assets or packages, "At least one asset or package path is required")
    asset_objects = []
    package_objects = []
    for path in assets:
        path = validate_game_path(asset_package_path(path))
        asset = unreal.load_asset(path)
        require(asset is not None, "Asset not found: " + path)
        asset_objects.append(asset)
    for path in packages:
        path = validate_game_path(asset_package_path(path))
        package = unreal.load_package(path)
        require(package is not None, "Package not found: " + path)
        package_objects.append(package)
    if asset_objects:
        for asset in asset_objects:
            require(unreal.EditorAssetLibrary.save_loaded_asset(asset, False),
                    "Could not save selected asset: " + object_path(asset), "save_failed")
            mark_changed(object_path(asset))
    if package_objects:
        saver = getattr(unreal, "EditorLoadingAndSavingUtils", None)
        require(saver is not None and hasattr(saver, "save_packages"), "Package save API is unavailable", "api_unavailable")
        require(saver.save_packages(package_objects, False), "Could not save selected packages")
        for package in package_objects:
            mark_changed(package.get_path_name())
    return {"assets_saved": [object_path(asset) for asset in asset_objects], "packages_saved": [package.get_path_name() for package in package_objects]}


def execute_create_blueprint(arguments):
    folder = validate_game_path(arguments["folder"])
    name = validate_name(arguments["name"])
    asset_path = folder + "/" + name
    object_path = asset_path + "." + name

    if unreal.EditorAssetLibrary.does_asset_exist(asset_path):
        if arguments.get("replace_existing", False):
            raise HarnessError("replacement_disabled", "Automatic replacement is disabled for safety: " + asset_path)
        mode = conflict_mode(arguments)
        require(mode != "fail", "Blueprint already exists: " + asset_path, "conflict")
        blueprint = unreal.load_asset(asset_path)
        require(isinstance(blueprint, unreal.Blueprint), "Existing asset is not a Blueprint: " + asset_path, "type_mismatch")
        return {
            "asset_path": object_path,
            "generated_class_path": object_path + "_C",
            "created": False,
            "reused": True,
        }

    if not unreal.EditorAssetLibrary.does_directory_exist(folder):
        require(
            unreal.EditorAssetLibrary.make_directory(folder),
            "Could not create directory: " + folder,
        )

    parent_class = load_unreal_class(arguments["parent_class"])
    factory = unreal.BlueprintFactory()
    factory.set_editor_property("parent_class", parent_class)
    blueprint = unreal.AssetToolsHelpers.get_asset_tools().create_asset(
        name, folder, None, factory
    )
    require(blueprint is not None, "Could not create Blueprint: " + asset_path)
    mark_changed(blueprint)
    unreal.BlueprintEditorLibrary.compile_blueprint(blueprint)
    if arguments.get("save", True):
        require(unreal.EditorAssetLibrary.save_loaded_asset(blueprint, False), "Could not save Blueprint", "save_failed")
    mark_changed(blueprint)
    return {
        "asset_path": object_path,
        "generated_class_path": object_path + "_C",
        "created": True,
        "reused": False,
    }


def finish_authoring(blueprint, arguments):
    status, diagnostics = compile_blueprint_checked(blueprint)
    save = arguments.get('save', True)
    if save:
        require(unreal.EditorAssetLibrary.save_loaded_asset(blueprint, False), 'Could not save Blueprint', 'save_failed')
    return dict(compiled=True, compile_status=status, compile_diagnostics=diagnostics, saved=save)


def execute_widget_create(arguments):
    folder = validate_game_path(arguments['folder'])
    name = validate_name(arguments['name'])
    package = folder + '/' + name
    if unreal.EditorAssetLibrary.does_asset_exist(package):
        require(conflict_mode(arguments) != 'fail', 'Widget Blueprint already exists', 'conflict')
        asset = unreal.load_asset(package)
        require(isinstance(asset, unreal.WidgetBlueprint), 'Expected a Widget Blueprint', 'type_mismatch')
        return dict(asset_path=object_path(asset), created=False, reused=True)
    factory = unreal.WidgetBlueprintFactory()
    asset = unreal.AssetToolsHelpers.get_asset_tools().create_asset(name, folder, unreal.WidgetBlueprint, factory)
    require(asset is not None, 'Widget Blueprint creation failed')
    mark_changed(asset)
    return dict(asset_path=object_path(asset), generated_class_path=object_path(asset) + '_C',
                created=True, **finish_authoring(asset, arguments))


def execute_widget_tree(arguments):
    asset = unreal.load_asset(validate_game_path(asset_package_path(arguments['blueprint'])))
    require(isinstance(asset, unreal.WidgetBlueprint), 'Expected a Widget Blueprint', 'type_mismatch')
    bridge = unreal.UnrealCodexWidgets
    if 'operations' in arguments:
        result = parse_graph_result(bridge.apply(object_path(asset), json.dumps(arguments['operations'], ensure_ascii=False)))
        mark_changed(asset)
        return dict(blueprint=object_path(asset), root=result['root'], widget_count=len(result['widgets']),
                    **finish_authoring(asset, arguments))
    result = parse_graph_result(bridge.inspect(object_path(asset)))
    result['compile_status'] = blueprint_status_name(asset.get_editor_property('status'))
    return result


def execute_state_machine(arguments):
    bp = unreal.load_asset(validate_game_path(asset_package_path(arguments['blueprint'])))
    require(isinstance(bp, unreal.Blueprint), 'Expected an Actor Blueprint', 'type_mismatch')
    require(isinstance(unreal.get_default_object(bp.generated_class()), unreal.Actor), 'State requires an Actor Blueprint')
    name = validate_name(arguments['component_name'])
    subsystem, root, components, handles = get_blueprint_components(bp)
    component = find_component(components, name)
    if component is not None:
        require(isinstance(component, unreal.HarnessStateComponent), 'Existing component is not a state machine')
    if 'transitions' in arguments:
        if component is not None:
            require(conflict_mode(arguments) == 'update', 'Updating existing state rules requires conflict_mode=update', 'conflict')
        rules = []
        for row in arguments['transitions']:
            rule = unreal.HarnessTransition()
            for key, value in row.items():
                rule.set_editor_property(key, value)
            rules.append(rule)
        mark_changed(bp)
        if component is None:
            add_component(bp, subsystem, root, components, handles, {
                'component_name': name, 'component_type': unreal.HarnessStateComponent.static_class().get_path_name()})
            component = components[name]
        component.modify()
        component.set_editor_properties(dict(initial_state=arguments['initial_state'],
                                             initial_flags=arguments.get('initial_flags', []), transitions=rules))
        return dict(blueprint=object_path(bp), component_name=name, **finish_authoring(bp, arguments))
    require(component is not None, 'State component not found', 'component_not_found')
    rows = []
    for rule in component.get_editor_property('transitions'):
        row = {k: str(rule.get_editor_property(k)) for k in ('source', 'signal', 'target')}
        row['delay'] = rule.get_editor_property('delay')
        for key in ('required_flags', 'blocked_flags', 'set_flags', 'clear_flags'):
            row[key] = list(map(str, rule.get_editor_property(key)))
        rows.append(row)
    sources = {r['source'].casefold() for r in rows}
    return dict(blueprint=object_path(bp), component_name=name,
                initial_state=str(component.get_editor_property('initial_state')),
                initial_flags=list(map(str, component.get_editor_property('initial_flags'))), transitions=rows,
                terminal_states=sorted({r['target'] for r in rows if r['target'].casefold() not in sources}),
                compile_status=blueprint_status_name(bp.get_editor_property('status')))


def configure_simple_material(material, arguments, clear_existing=False):
    base_color = make_linear_color(
        arguments.get("base_color"), [0.18, 0.20, 0.22, 1.0]
    )
    metallic = float(arguments.get("metallic", 0.0))
    roughness = float(arguments.get("roughness", 0.5))
    require(0.0 <= metallic <= 1.0, "metallic must be between 0 and 1")
    require(0.0 <= roughness <= 1.0, "roughness must be between 0 and 1")
    if clear_existing:
        unreal.MaterialEditingLibrary.delete_all_material_expressions(material)

    base_expression = unreal.MaterialEditingLibrary.create_material_expression(
        material, unreal.MaterialExpressionVectorParameter, -400, -120
    )
    require(base_expression is not None, "Could not create Base Color expression")
    base_expression.set_editor_property("parameter_name", "BaseColor")
    base_expression.set_editor_property("default_value", base_color)
    require(
        unreal.MaterialEditingLibrary.connect_material_property(
            base_expression, "", unreal.MaterialProperty.MP_BASE_COLOR
        ),
        "Could not connect Base Color",
    )

    metallic_expression = unreal.MaterialEditingLibrary.create_material_expression(
        material, unreal.MaterialExpressionScalarParameter, -400, 40
    )
    require(metallic_expression is not None, "Could not create Metallic expression")
    metallic_expression.set_editor_property("parameter_name", "Metallic")
    metallic_expression.set_editor_property("default_value", metallic)
    require(
        unreal.MaterialEditingLibrary.connect_material_property(
            metallic_expression, "", unreal.MaterialProperty.MP_METALLIC
        ),
        "Could not connect Metallic",
    )

    roughness_expression = unreal.MaterialEditingLibrary.create_material_expression(
        material, unreal.MaterialExpressionScalarParameter, -400, 180
    )
    require(roughness_expression is not None, "Could not create Roughness expression")
    roughness_expression.set_editor_property("parameter_name", "Roughness")
    roughness_expression.set_editor_property("default_value", roughness)
    require(
        unreal.MaterialEditingLibrary.connect_material_property(
            roughness_expression, "", unreal.MaterialProperty.MP_ROUGHNESS
        ),
        "Could not connect Roughness",
    )

    if "emissive_color" in arguments:
        emissive = unreal.MaterialEditingLibrary.create_material_expression(
            material, unreal.MaterialExpressionVectorParameter, -400, 320
        )
        require(emissive is not None, "Could not create Emissive Color expression")
        emissive.set_editor_property("parameter_name", "EmissiveColor")
        emissive.set_editor_property("default_value", make_linear_color(arguments["emissive_color"], [0, 0, 0, 1]))
        require(unreal.MaterialEditingLibrary.connect_material_property(
            emissive, "", unreal.MaterialProperty.MP_EMISSIVE_COLOR
        ), "Could not connect Emissive Color")

    unreal.MaterialEditingLibrary.recompile_material(material)
    return base_color, metallic, roughness


def execute_create_material(arguments):
    folder = validate_game_path(arguments["folder"])
    name = validate_name(arguments["name"])
    asset_path = folder + "/" + name
    result_path = asset_path + "." + name
    mode = conflict_mode(arguments)
    exists = unreal.EditorAssetLibrary.does_asset_exist(asset_path)

    if arguments.get("replace_existing", False):
        raise HarnessError("replacement_disabled", "Automatic replacement is disabled for safety: " + asset_path)
    if exists:
        require(mode != "fail", "Material already exists: " + asset_path, "conflict")
        material = unreal.load_asset(asset_path)
        require(isinstance(material, unreal.Material), "Existing asset is not a Material: " + asset_path, "type_mismatch")
        if mode == "reuse":
            return {"asset_path": object_path(material), "created": False, "reused": True, "updated": False}
    else:
        if not unreal.EditorAssetLibrary.does_directory_exist(folder):
            require(
                unreal.EditorAssetLibrary.make_directory(folder),
                "Could not create directory: " + folder,
            )
        material = unreal.AssetToolsHelpers.get_asset_tools().create_asset(
            name, folder, unreal.Material, unreal.MaterialFactoryNew()
        )
        require(material is not None, "Could not create Material: " + asset_path)

    mark_changed(material)
    base_color, metallic, roughness = configure_simple_material(
        material, arguments, clear_existing=exists and mode == "update"
    )
    if arguments.get("save", True):
        require(
            unreal.EditorAssetLibrary.save_loaded_asset(material, False),
            "Could not save Material: " + asset_path,
        )
    mark_changed(material)
    return {
        "asset_path": result_path,
        "base_color": [base_color.r, base_color.g, base_color.b, base_color.a],
        "metallic": metallic,
        "roughness": roughness,
        "created": not exists,
        "reused": False,
        "updated": exists and mode == "update",
    }


def execute_inspect_material(arguments):
    path = validate_game_path(asset_package_path(arguments["material"]))
    material = unreal.load_asset(path)
    require(material is not None, "Material not found: " + path)
    editing = unreal.MaterialEditingLibrary
    result = {
        "path": object_path(material),
        "class": material.get_class().get_path_name(),
        "scalar_parameters": [],
        "vector_parameters": [],
        "static_switch_parameters": [],
    }
    for parameter in editing.get_scalar_parameter_names(material):
        name = str(parameter)
        item = {"name": name}
        if isinstance(material, unreal.MaterialInstanceConstant):
            item["value"] = float(editing.get_material_instance_scalar_parameter_value(material, parameter))
        elif isinstance(material, unreal.Material):
            item["value"] = float(editing.get_material_default_scalar_parameter_value(material, parameter))
        result["scalar_parameters"].append(item)
    for parameter in editing.get_vector_parameter_names(material):
        name = str(parameter)
        item = {"name": name}
        if isinstance(material, unreal.MaterialInstanceConstant):
            color = editing.get_material_instance_vector_parameter_value(material, parameter)
            item["value"] = [color.r, color.g, color.b, color.a]
        elif isinstance(material, unreal.Material):
            color = editing.get_material_default_vector_parameter_value(material, parameter)
            item["value"] = [color.r, color.g, color.b, color.a]
        result["vector_parameters"].append(item)
    for parameter in editing.get_static_switch_parameter_names(material):
        name = str(parameter)
        item = {"name": name}
        if isinstance(material, unreal.MaterialInstanceConstant):
            item["value"] = bool(editing.get_material_instance_static_switch_parameter_value(material, parameter))
        elif isinstance(material, unreal.Material):
            item["value"] = bool(editing.get_material_default_static_switch_parameter_value(material, parameter))
        result["static_switch_parameters"].append(item)
    if isinstance(material, unreal.MaterialInstanceConstant):
        result["parent"] = object_path(material.get_editor_property("parent"))
    elif isinstance(material, unreal.Material):
        result["expression_count"] = int(editing.get_num_material_expressions(material))
        get_input = getattr(editing, "get_material_property_input_node", None)
        if get_input is not None:
            result["emissive_connected"] = get_input(material, unreal.MaterialProperty.MP_EMISSIVE_COLOR) is not None
    return result


def execute_create_material_instance(arguments):
    folder = validate_game_path(arguments["folder"])
    name = validate_name(arguments["name"])
    parent_path = validate_game_path(asset_package_path(arguments["parent"]))
    asset_path = folder + "/" + name
    require(
        not unreal.EditorAssetLibrary.does_asset_exist(asset_path),
        "Material instance already exists: " + asset_path,
    )
    parent = unreal.load_asset(parent_path)
    require(parent is not None, "Parent material not found: " + parent_path)
    if not unreal.EditorAssetLibrary.does_directory_exist(folder):
        require(unreal.EditorAssetLibrary.make_directory(folder), "Could not create directory: " + folder)
    instance = unreal.AssetToolsHelpers.get_asset_tools().create_asset(
        name, folder, unreal.MaterialInstanceConstant, unreal.MaterialInstanceConstantFactoryNew()
    )
    require(instance is not None, "Could not create Material Instance: " + asset_path)
    mark_changed(instance)
    unreal.MaterialEditingLibrary.set_material_instance_parent(instance, parent)
    if arguments.get("save", True):
        require(unreal.EditorAssetLibrary.save_loaded_asset(instance, False), "Could not save material instance", "save_failed")
    mark_changed(instance)
    return {"asset_path": object_path(instance), "parent": object_path(parent)}


def execute_set_material_instance_parameters(arguments):
    path = validate_game_path(asset_package_path(arguments["material_instance"]))
    instance = unreal.load_asset(path)
    require(
        isinstance(instance, unreal.MaterialInstanceConstant),
        "Material Instance Constant not found: " + path,
    )
    editing = unreal.MaterialEditingLibrary
    changed = {"scalar": [], "vector": [], "static_switch": []}
    for name, value in arguments.get("scalar", {}).items():
        editing.set_material_instance_scalar_parameter_value(instance, unreal.Name(str(name)), float(value))
        actual = editing.get_material_instance_scalar_parameter_value(instance, unreal.Name(str(name)))
        require(abs(float(actual) - float(value)) < 0.0001, "Scalar parameter not found: " + str(name))
        changed["scalar"].append(str(name))
    for name, value in arguments.get("vector", {}).items():
        editing.set_material_instance_vector_parameter_value(
            instance, unreal.Name(str(name)), make_linear_color(value, [0.0, 0.0, 0.0, 1.0])
        )
        actual = editing.get_material_instance_vector_parameter_value(instance, unreal.Name(str(name)))
        expected = make_linear_color(value, [0.0, 0.0, 0.0, 1.0])
        require(all(abs(float(getattr(actual, channel)) - float(getattr(expected, channel))) < 0.0001 for channel in ("r", "g", "b", "a")), "Vector parameter not found: " + str(name))
        changed["vector"].append(str(name))
    for name, value in arguments.get("static_switch", {}).items():
        require(
            editing.set_material_instance_static_switch_parameter_value(instance, str(name), bool(value)),
            "Static switch parameter not found: " + str(name),
        )
        changed["static_switch"].append(str(name))
    if arguments.get("save", True):
        require(unreal.EditorAssetLibrary.save_loaded_asset(instance, False), "Could not save material instance", "save_failed")
    mark_changed(instance)
    changed["material_instance"] = object_path(instance)
    return changed


def get_blueprint_components(blueprint):
    subsystem = unreal.get_engine_subsystem(unreal.SubobjectDataSubsystem)
    handles = subsystem.k2_gather_subobject_data_for_blueprint(blueprint)
    require(len(handles) > 0, "Blueprint does not contain subobject data")
    library = unreal.SubobjectDataBlueprintFunctionLibrary
    components = {}
    component_handles = {}
    for handle in handles:
        try:
            data = library.get_data(handle)
            display_name = str(library.get_display_name(data))
            variable_name = str(library.get_variable_name(data))
            component = library.get_object_for_blueprint(data, blueprint)
            if component is not None:
                components[display_name] = component
                components[variable_name] = component
                components[component.get_name()] = component
            component_handles[display_name] = handle
            component_handles[variable_name] = handle
        except Exception:
            pass
    return subsystem, handles[0], components, component_handles


def blueprint_component_hierarchy(blueprint):
    """Read the editor subobject tree, including inherited component templates.

    Template get_attach_parent() is not authoritative for an SCS Blueprint.
    Unknown hierarchy remains explicit instead of being reported as a root.
    """
    subsystem = unreal.get_engine_subsystem(unreal.SubobjectDataSubsystem)
    library = unreal.SubobjectDataBlueprintFunctionLibrary
    handles = subsystem.k2_gather_subobject_data_for_blueprint(blueprint)
    result = {}

    def component_name(data, component):
        name = str(library.get_variable_name(data))
        if not name or name == 'None':
            name = component.get_name()
        return name.removesuffix('_GEN_VARIABLE')

    for handle in handles:
        try:
            data = library.get_data(handle)
            component = library.get_object_for_blueprint(data, blueprint)
            if component is None or not library.is_component(data):
                continue
            item = dict(component_name=component_name(data, component), parent=None,
                        children=[], hierarchy_known=False, is_root=False)
            result[object_path(component)] = item
            parent_handle = library.get_parent_handle(data)
            is_root = bool(library.is_root_component(data))
            if library.is_handle_valid(parent_handle):
                parent_data = library.get_data(parent_handle)
                if library.is_component(parent_data):
                    parent = library.get_object_for_blueprint(parent_data, blueprint)
                    if parent is None:
                        continue
                    item['parent'] = component_name(parent_data, parent)
                    item['hierarchy_known'] = True
                else:
                    # The editor actor node owns root SceneComponents and
                    # non-spatial ActorComponents directly.
                    item['hierarchy_known'] = True
            elif is_root:
                item['hierarchy_known'] = True
            item['is_root'] = is_root
        except Exception:
            # Older SDKs may omit hierarchy APIs. Preserve inspection of the
            # remaining fields without claiming an attachment was verified.
            continue
    by_name = {}
    for item in result.values():
        by_name.setdefault(item['component_name'], []).append(item)
    for item in result.values():
        if not item['hierarchy_known'] or item['parent'] is None:
            continue
        parents = by_name.get(item['parent'], [])
        if len(parents) == 1:
            parents[0]['children'].append(item['component_name'])
        else:
            item['hierarchy_known'] = False
    for item in result.values():
        item['children'].sort()
    return result


def execute_inspect_blueprint(arguments):
    blueprint_path = validate_game_path(asset_package_path(arguments["blueprint"]))
    blueprint = unreal.load_asset(blueprint_path)
    require(isinstance(blueprint, unreal.Blueprint), "Blueprint not found: " + blueprint_path)
    _, _, components, _ = get_blueprint_components(blueprint)
    requested = {}
    if "properties" in arguments:
        if "component_name" in arguments:
            name = arguments["component_name"]
            target = find_component(components, name)
            require(target is not None, "Component not found: " + name, "component_not_found")
        else:
            generated = blueprint.generated_class()
            require(generated is not None, "Blueprint has no generated class", "class_not_found")
            target = unreal.get_default_object(generated)
            require(target is not None, "Blueprint defaults unavailable", "object_not_found")
        readback = inspect_property_values(target, arguments)
        requested = {"inspected_object": readback["object"], "properties": readback["properties"]}
    unique_components = []
    hierarchy = blueprint_component_hierarchy(blueprint)
    seen = set()
    for component in components.values():
        identity = object_path(component)
        if identity in seen:
            continue
        seen.add(identity)
        item = {
            "name": component.get_name(),
            "path": identity,
            "class": component.get_class().get_path_name(),
        }
        item.update(hierarchy.get(identity, dict(
            component_name=component.get_name().removesuffix('_GEN_VARIABLE'),
            parent=None, children=[], hierarchy_known=False, is_root=False)))
        if isinstance(component, unreal.SceneComponent):
            item["relative_location"] = vector_values(component.get_editor_property("relative_location"))
            item["relative_rotation"] = rotator_values(component.get_editor_property("relative_rotation"))
            item["relative_scale"] = vector_values(component.get_editor_property("relative_scale3d"))
        if isinstance(component, unreal.PrimitiveComponent):
            item["collision_profile_name"] = str(component.get_collision_profile_name())
        if isinstance(component, unreal.MeshComponent):
            item["materials"] = [
                object_path(component.get_material(slot))
                for slot in range(component.get_num_materials())
            ]
        if isinstance(component, unreal.StaticMeshComponent):
            item["static_mesh"] = object_path(component.get_editor_property("static_mesh"))
        unique_components.append(item)
    graphs = []
    parent_class = None
    generated_class = object_path(blueprint.generated_class())
    bridge = getattr(unreal, "UnrealCodexGraphLibrary", None)
    if bridge is not None:
        graph_data = parse_graph_result(bridge.list_graphs(object_path(blueprint)))
        graphs = graph_data["graphs"]
        parent_class = graph_data.get("parent_class")
        generated_class = graph_data.get("generated_class", generated_class)
    return {
        "path": object_path(blueprint),
        "parent_class": parent_class,
        "generated_class": generated_class,
        "compile_status": blueprint_status_name(blueprint.get_editor_property("status")),
        "components": unique_components,
        **requested,
        "graphs": graphs,
    }


def blueprint_status_name(status):
    """Return the stable Unreal enum member name, without repr formatting."""
    name = getattr(status, "name", None)
    if isinstance(name, str) and name:
        return name.rsplit(".", 1)[-1]
    text = str(status)
    if "." in text:
        text = text.rsplit(".", 1)[-1]
    if ":" in text:
        text = text.split(":", 1)[0]
    return text.strip(" <>'")


def blueprint_compile_diagnostics(blueprint):
    """Return the supported diagnostic shape.

    UE 5.8's Unreal Python BlueprintEditorLibrary compile call exposes no
    compiler-message collection.  Do not scrape editor logs: report the
    limitation while keeping a stable, structured envelope for callers.
    """
    return {
        "warnings": [],
        "errors": [],
        "available": False,
        "limitation": "Unreal Python exposes Blueprint status but not Kismet compiler messages",
    }


def compile_blueprint_checked(blueprint):
    unreal.BlueprintEditorLibrary.compile_blueprint(blueprint)
    status = blueprint.get_editor_property("status")
    compile_status = blueprint_status_name(status)
    diagnostics = blueprint_compile_diagnostics(blueprint)
    require(
        status != unreal.BlueprintStatus.BS_ERROR,
        "Blueprint compilation failed: " + object_path(blueprint),
        "blueprint_compile_failed",
    )
    return compile_status, diagnostics


def execute_compile_blueprint(arguments):
    blueprint_path = validate_game_path(asset_package_path(arguments["blueprint"]))
    blueprint = unreal.load_asset(blueprint_path)
    require(isinstance(blueprint, unreal.Blueprint), "Blueprint not found: " + blueprint_path)
    compile_status, diagnostics = compile_blueprint_checked(blueprint)
    if arguments.get("save", False):
        require(unreal.EditorAssetLibrary.save_loaded_asset(blueprint, False), "Could not save Blueprint", "save_failed")
    mark_changed(blueprint)
    return {
        "blueprint": object_path(blueprint),
        "compiled": True,
        "compile_status": compile_status,
        "diagnostics": diagnostics,
        "saved": bool(arguments.get("save", False)),
    }


def reparent_component(blueprint, subsystem, root_handle, components, operation):
    child = find_component(components, operation['component_name'])
    parent = find_component(components, operation['attach_to'])
    require(child is not None and parent is not None, 'Unknown child or parent component', 'component_not_found')
    require(isinstance(child, unreal.SceneComponent) and isinstance(parent, unreal.SceneComponent),
            'Attachment requires two SceneComponents', 'invalid_attachment')
    tree = blueprint_component_hierarchy(blueprint)
    node = tree.get(object_path(child))
    owner = tree.get(object_path(parent))
    require(node and owner and node['hierarchy_known'] and not node['is_root'],
            'Cannot move a root or unidentified component', 'invalid_attachment')
    visited = {node['component_name']}
    cursor = owner
    while True:
        require(cursor['hierarchy_known'] and cursor['component_name'] not in visited,
                'Cyclic or unknown component hierarchy', 'invalid_attachment')
        visited.add(cursor['component_name'])
        if cursor['parent'] is None:
            break
        ancestors = [row for row in tree.values() if row['component_name'] == cursor['parent']]
        require(len(ancestors) == 1, 'Ambiguous parent chain', 'invalid_attachment')
        cursor = ancestors[0]
    changed = node['parent'] != owner['component_name']
    if changed:
        source = subsystem.find_handle_for_object(root_handle, child, blueprint)
        destination = subsystem.find_handle_for_object(root_handle, parent, blueprint)
        library = unreal.SubobjectDataBlueprintFunctionLibrary
        require(library.is_handle_valid(source) and library.is_handle_valid(destination),
                'Missing Blueprint subobject handle', 'invalid_attachment')
        mark_changed(blueprint)
        require(subsystem.attach_subobject(destination, source), 'Editor refused attachment', 'invalid_attachment')
        actual = blueprint_component_hierarchy(blueprint).get(object_path(child), {})
        require(actual.get('hierarchy_known') and actual.get('parent') == owner['component_name'],
                'Attachment did not match the requested parent', 'invalid_attachment')
    return dict(operation='reparent_component', component=node['component_name'],
                parent=owner['component_name'], previous_parent=node['parent'], changed=changed)


def add_component(blueprint, subsystem, root_handle, components, component_handles, operation):
    component_name = validate_name(operation["component_name"])
    parent_name = operation.get('attach_to')
    parent_component = None
    parent_handle = root_handle
    if parent_name is not None:
        parent_component = find_component(components, parent_name)
        require(parent_component is not None, 'Attachment parent not found: ' + parent_name, 'component_not_found')
        require(isinstance(parent_component, unreal.SceneComponent),
                'Attachment parent must be a SceneComponent: ' + parent_name, 'invalid_attachment')
        library = unreal.SubobjectDataBlueprintFunctionLibrary
        parent_handle = subsystem.find_handle_for_object(root_handle, parent_component, blueprint)
        require(library.is_handle_valid(parent_handle),
                'Attachment parent handle unavailable: ' + parent_name, 'invalid_attachment')
    existing = find_component(components, component_name)
    if existing is not None:
        mode = conflict_mode(operation)
        require(mode != "fail", "Component already exists: " + component_name, "conflict")
        if parent_component is not None:
            hierarchy = blueprint_component_hierarchy(blueprint)
            actual = hierarchy.get(object_path(existing), {})
            expected = hierarchy.get(object_path(parent_component), {}).get('component_name')
            require(actual.get('hierarchy_known') and expected is not None and actual.get('parent') == expected,
                    'Existing component has a different or unknown attachment: ' + component_name, 'conflict')
        return {
            "operation": "add_component",
            "component": component_name,
            "created": False,
            "reused": True,
        }
    component_class = load_unreal_class(operation["component_type"])
    if parent_component is not None:
        require(unreal.MathLibrary.class_is_child_of(component_class, unreal.SceneComponent.static_class()),
                'Only SceneComponents can use attach_to', 'invalid_attachment')
    params = unreal.AddNewSubobjectParams(
        parent_handle=parent_handle,
        new_class=component_class,
        blueprint_context=blueprint,
    )
    mark_changed(blueprint)
    new_handle, fail_reason = subsystem.add_new_subobject(params)
    require(not str(fail_reason).strip(), "Could not add component: " + str(fail_reason))
    require(
        subsystem.rename_subobject(handle=new_handle, new_name=unreal.Text(component_name)),
        "Could not rename component to: " + component_name,
    )
    library = unreal.SubobjectDataBlueprintFunctionLibrary
    component = library.get_object_for_blueprint(library.get_data(new_handle), blueprint)
    require(component is not None, "Could not access created component: " + component_name)
    components[component_name] = component
    component_handles[component_name] = new_handle
    return {
        "operation": "add_component",
        "component": component_name,
        "created": True,
        "reused": False,
    }


def decode_property_value(value):
    if isinstance(value, list):
        return [decode_property_value(item) for item in value]
    if isinstance(value, dict):
        kind = value.get("$type")
        if kind is not None:
            require(set(value) <= {"$type", "path", "name"}, "Typed value has unknown fields", "invalid_typed_value")
            if kind in {"object", "class", "soft_object", "soft_class"}:
                path = value.get("path")
                require(isinstance(path, str) and path, "Typed reference requires a path", "invalid_typed_value")
                if kind == "object":
                    resolved = unreal.load_object(None, path)
                    require(resolved is not None, "Object reference not found: " + path, "reference_not_found")
                    return resolved
                if kind == "class":
                    resolved = unreal.load_class(None, path)
                    require(resolved is not None, "Class reference not found: " + path, "reference_not_found")
                    return resolved
                constructor = getattr(unreal, "SoftObjectPath", None) if kind == "soft_object" else getattr(unreal, "SoftClassPath", None)
                require(constructor is not None, "Soft reference API is unavailable", "api_unavailable")
                return constructor(path)
            if kind == "enum":
                name = value.get("name")
                require(isinstance(name, str) and name, "Typed enum requires a name", "invalid_typed_value")
                return name
            raise HarnessError("invalid_typed_value", "Unsupported typed value: " + str(kind))
        return {str(key): decode_property_value(item) for key, item in value.items()}
    return value


def convert_property_value(property_name, value):
    value = decode_property_value(value)
    asset_properties = {"static_mesh", "skeletal_mesh", "material", "child_actor_class"}
    if property_name in asset_properties and isinstance(value, str) and value.startswith("/"):
        asset = unreal.load_asset(value)
        require(asset is not None, "Could not load asset: " + value)
        return asset
    return value


def prepare_property_value(target, name, value):
    """Resolve reference paths using the property's reflected type."""
    metadata = reflected_property_metadata(target, name)
    require(metadata.get("writable") is not False, "Property is not writable: " + name, "property_not_writable")
    expected = metadata.get("type")
    if expected in {"object", "class"} and isinstance(value, str) and value.startswith("/"):
        value = {"$type": expected, "path": value}
    if not metadata:
        return convert_property_value(name, value)
    value = decode_property_value(value)
    if expected in {"object", "class"} and value is not None:
        require(not isinstance(value, (str, dict, list, int, float, bool)),
                "Property requires a typed reference: " + name, "property_type_mismatch")
        allowed = metadata.get("class")
        if allowed:
            allowed_class = unreal.load_class(None, allowed)
            actual_class = value if expected == "class" else value.get_class()
            require(actual_class is not None and allowed_class is not None,
                    "Reference class unavailable: " + name, "reference_type_mismatch")
            # Use Unreal inheritance, never lexical path prefixes.
            checker = getattr(getattr(unreal, "MathLibrary", None), "class_is_child_of", None)
            if checker is not None:
                require(checker(actual_class, allowed_class), "Reference class is incompatible: " + name,
                        "reference_type_mismatch")
    return value


def find_component(components, component_name):
    component = components.get(component_name)
    if component is not None:
        return component
    normalized = ''.join(c for c in str(component_name).casefold() if c.isalnum())
    normalized = normalized.removesuffix("genvariable")
    matches = []
    for candidate_name, candidate in components.items():
        candidate_normalized = ''.join(c for c in str(candidate_name).casefold() if c.isalnum())
        candidate_normalized = candidate_normalized.removesuffix("genvariable")
        if candidate_normalized == normalized and candidate not in matches:
            matches.append(candidate)
    require(
        len(matches) <= 1,
        "Component name is ambiguous: " + component_name,
    )
    return matches[0] if matches else None


def set_component_property(components, operation):
    component_name = operation["component_name"]
    component = find_component(components, component_name)
    require(component is not None, "Component not found: " + component_name)
    property_name = operation["property"]
    component.set_editor_property(
        property_name, prepare_property_value(component, property_name, operation["value"])
    )
    return {
        "operation": "set_component_property",
        "component": component_name,
        "property": property_name,
    }


def set_collision_profile(components, operation):
    name = operation["component_name"]
    component = find_component(components, name)
    require(isinstance(component, unreal.PrimitiveComponent),
            "Expected a primitive component: " + name, "invalid_component")
    profile = operation["profile"]
    # Unreal silently falls back to Custom for unknown presets. Resolve the
    # project-specific name on a transient primitive before touching the SCS.
    require(profile.strip() == profile and profile.casefold() not in {"none", "custom", ""},
            "Expected a named collision preset", "invalid_collision_profile")
    probe = unreal.new_object(unreal.BoxComponent)
    probe.set_collision_profile_name(profile, False)
    require(str(probe.get_collision_profile_name()).casefold() == profile.casefold(),
            "Unknown collision preset: " + profile, "invalid_collision_profile")
    component.modify()
    component.set_collision_profile_name(profile, False)
    actual = str(component.get_collision_profile_name())
    require(actual.casefold() == profile.casefold(), "Collision preset not applied: " + name,
            "collision_profile_mismatch")
    return {"operation": "set_collision_profile", "component": name, "profile": actual}


def set_component_material(components, operation):
    component_name = operation["component_name"]
    component = find_component(components, component_name)
    require(component is not None, "Component not found: " + component_name)
    slot = int(operation.get("slot", 0))
    require(slot >= 0, "Material slot must be zero or greater")
    material_path = operation["material"]
    material = unreal.load_asset(material_path)
    require(material is not None, "Could not load material: " + material_path)
    component.set_material(slot, material)
    return {
        "operation": "set_component_material",
        "component": component_name,
        "slot": slot,
        "material": material_path,
    }


def set_component_transform(components, operation):
    component_name = operation["component_name"]
    component = find_component(components, component_name)
    require(component is not None, "Component not found: " + component_name)
    component.set_editor_property(
        "relative_location", make_vector(operation.get("location"), [0.0, 0.0, 0.0])
    )
    component.set_editor_property("relative_rotation", make_rotator(operation.get("rotation")))
    component.set_editor_property(
        "relative_scale3d", make_vector(operation.get("scale"), [1.0, 1.0, 1.0])
    )
    return {"operation": "set_component_transform", "component": component_name}


def validate_variable_operation(blueprint, operation, projected=None):
    """Resolve and check variable edits without writing to the Blueprint."""
    name = operation.get("name")
    require(isinstance(name, str) and name, "Variable name must be a non-empty string")
    variable_type = operation.get("variable_type", "bool")
    require(isinstance(variable_type, str), "Variable type must be a string")
    basic_types = _CONTRACT["OPERATION_SCHEMAS"]["add_variable"]["properties"]["variable_type"]["enum"]
    normalized_type = variable_type.strip().lower()
    require(normalized_type in basic_types, "Unsupported Blueprint variable type: " + variable_type)
    lib = unreal.BlueprintEditorLibrary
    pin_type = (lib.get_struct_type(unreal.Vector.static_struct()) if normalized_type == "vector"
                else lib.get_basic_type_by_name(normalized_type))
    require(pin_type is not None, "Could not resolve Blueprint variable type: " + variable_type)
    container = operation.get("container", "scalar")
    if container == "array":
        pin_type = lib.get_array_type(pin_type)
    key = name.casefold()
    planned = (projected or {}).get(key)
    existing = planned if planned is not None else lib.get_member_variable_type(blueprint, name) if blueprint is not None else None
    if existing is not None:
        mode = operation.get("conflict_mode", "fail")
        require(mode in {"reuse", "update"}, "Blueprint variable already exists: " + name)
        require((planned is not None or key in {str(n).casefold() for n in lib.list_member_variable_names(blueprint, False)})
                and existing.export_text() == pin_type.export_text(),
                "Variable must be local and match the requested type and container: " + name)
        require(mode == "update" or "instance_editable" not in operation,
                "Use update to set instance_editable on an existing variable: " + name
                + "; to preserve its settings use reuse without instance_editable")
    if projected is not None:
        projected[key] = pin_type
    return pin_type, existing, normalized_type, container


def validate_blueprint_variable_edits(arguments, projected=None, new_blueprint=False, blueprint=None):
    variables = [raw for raw in arguments.get("operations", []) if raw.get("operation") == "add_variable"]
    if not variables:
        return
    if blueprint is None:
        blueprint = unreal.load_asset(asset_package_path(arguments["blueprint"]))
    require(blueprint is not None or new_blueprint, "Blueprint not found: " + arguments["blueprint"])
    planned = {} if projected is None else projected
    for raw in variables:
        operation = dict(raw)
        operation.setdefault("conflict_mode", arguments.get("conflict_mode", "fail"))
        validate_variable_operation(blueprint, operation, planned)


def validate_variable_preflight(commands):
    """Project literal variable edits across a batch before publishing its plan."""
    projected = {}
    created = set()
    sources = {}
    for command in commands:
        arguments = command.get("arguments", {})
        if command.get("condition") or any(_CONTRACT["references"](arguments)):
            continue
        if command["action"] in {"blueprint.create", "blueprint.widget.create", "asset.create"}:
            created.add(asset_package_path(arguments["folder"].rstrip("/") + "/" + arguments["name"]).casefold())
        if command["action"] == "asset.duplicate":
            destination = asset_package_path(arguments["destination"]).casefold()
            source = asset_package_path(arguments["source"])
            sources[destination] = sources.get(source.casefold(), source)
            projected[destination] = dict(projected.get(source.casefold(), {}))
            if source.casefold() in created:
                created.add(destination)
        if command["action"] != "blueprint.edit":
            continue
        path = asset_package_path(arguments["blueprint"]).casefold()
        if path in sources:
            arguments = dict(arguments, blueprint=sources[path])
        validate_blueprint_variable_edits(arguments, projected.setdefault(path, {}), path in created)


def add_variable(blueprint, operation):
    pin_type, existing, normalized_type, container = validate_variable_operation(blueprint, operation)
    lib = unreal.BlueprintEditorLibrary
    name = operation["name"]
    if existing is None:
        require(lib.add_member_variable(blueprint, name, pin_type), "Failed to add Blueprint variable: " + name)
    if "instance_editable" in operation:
        lib.set_blueprint_variable_instance_editable(blueprint, name, operation["instance_editable"])
    return {"operation": "add_variable", "name": name, "variable_type": normalized_type,
            "container": container, "created": existing is None}


def set_class_property(blueprint, operation):
    generated_class = blueprint.generated_class()
    require(generated_class is not None, "Blueprint does not have a generated class")
    property_name = operation["property"]
    target = unreal.get_default_object(generated_class)
    target.set_editor_property(property_name, prepare_property_value(target, property_name, operation["value"]))
    return {"operation": "set_class_property", "property": property_name}


def check_component_attachments(blueprint, attachments):
    """Reacquire templates after compilation, which can replace component objects."""
    _, _, components, _ = get_blueprint_components(blueprint)
    tree = blueprint_component_hierarchy(blueprint)
    gaps = []
    for name, parent in attachments.items():
        child = find_component(components, name)
        owner = find_component(components, parent)
        require(child is not None and owner is not None, 'Attachment endpoint disappeared: ' + name,
                'component_not_found')
        observed = tree.get(object_path(child), {})
        expected = tree.get(object_path(owner), {}).get('component_name')
        if not observed.get('hierarchy_known') or not expected:
            gaps.append(dict(requirement=name + ' -> ' + parent,
                             reason='Editor did not expose the component parent after editing',
                             missing_capability='blueprint.inspect components.parent'))
        else:
            require(observed.get('parent') == expected, 'Unexpected component parent: ' + name,
                    'invalid_attachment')
    return gaps


def execute_edit_blueprint(arguments):
    blueprint_path = asset_package_path(arguments["blueprint"])
    blueprint = unreal.load_asset(blueprint_path)
    require(blueprint is not None, "Blueprint not found: " + blueprint_path)
    validate_blueprint_variable_edits(arguments, blueprint=blueprint)
    subsystem, root_handle, components, component_handles = get_blueprint_components(blueprint)
    operation_results = []
    attachments = {}
    pending_variables = False

    for operation in arguments.get("operations", []):
        operation = dict(operation)
        operation.setdefault("conflict_mode", arguments.get("conflict_mode", "fail"))
        name = operation.get("operation")
        if name not in {"add_component", "reparent_component"}:
            mark_changed(blueprint)
        if name == "add_component":
            result = add_component(
                blueprint, subsystem, root_handle, components, component_handles, operation
            )
        elif name == "reparent_component":
            result = reparent_component(blueprint, subsystem, root_handle, components, operation)
        elif name == "set_component_property":
            result = set_component_property(components, operation)
        elif name == "set_collision_profile":
            result = set_collision_profile(components, operation)
        elif name == "set_component_material":
            result = set_component_material(components, operation)
        elif name == "set_component_transform":
            result = set_component_transform(components, operation)
        elif name == "set_class_property":
            # Structural edits invalidate the generated class and its default object.
            if pending_variables:
                require(arguments.get("compile", True), "Compile new variables before setting defaults")
                compile_blueprint_checked(blueprint)
                pending_variables = False
            result = set_class_property(blueprint, operation)
        elif name == "add_variable":
            result = add_variable(blueprint, operation)
            pending_variables |= result["created"] or "instance_editable" in operation
        else:
            raise RuntimeError("Unsupported Blueprint operation: " + str(name))
        if operation.get('attach_to'):
            attachments[result['component']] = operation['attach_to']
        operation_results.append(result)

    compile_status = None
    diagnostics = None
    if arguments.get("compile", True):
        compile_status, diagnostics = compile_blueprint_checked(blueprint)
    gaps = check_component_attachments(blueprint, attachments) if attachments else []
    if arguments.get("save", True):
        require(unreal.EditorAssetLibrary.save_loaded_asset(blueprint, False), "Could not save Blueprint", "save_failed")
    mark_changed(blueprint)
    return {
        "compile_diagnostics": diagnostics,
        "blueprint": blueprint_path,
        "operations": operation_results,
        "verification_gaps": gaps,
        "compiled": arguments.get("compile", True),
        "compile_status": compile_status,
        "saved": arguments.get("save", True),
    }


def map_package(path, project_only=False):
    root = 'Game' if project_only else '(?:Game|Engine)'
    require(re.fullmatch('/' + root + r'(?:/\w+)*?/(?P<map>\w+)(?:\.(?P=map))?', path),
            'Invalid map package path: ' + path)
    return asset_package_path(path)


def execute_open_level(arguments):
    target = map_package(arguments['level'], project_only=True)
    template = map_package(arguments['template']) if 'template' in arguments else None
    editor = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem)
    levels = unreal.get_editor_subsystem(unreal.LevelEditorSubsystem)
    saving = unreal.EditorLoadingAndSavingUtils
    require(not saving.get_dirty_map_packages() and not saving.get_dirty_content_packages(),
            'Cannot switch levels with unsaved changes. Save them in Unreal first.', 'conflict')
    if template:
        require(not package_file_exists(target) and not unreal.EditorAssetLibrary.does_asset_exist(target),
                'Destination already exists: ' + target, 'conflict')
    source = template or target
    # Commandlets can start before the registry has indexed engine templates.
    if hasattr(unreal, 'AssetRegistryHelpers'):
        unreal.AssetRegistryHelpers.get_asset_registry().scan_paths_synchronous([source.rsplit('/', 1)[0]])
    info = unreal.EditorAssetLibrary.find_asset_data(source)
    require(info and str(info.asset_class_path.asset_name) == 'World', 'Map not found or not a World: ' + source)
    if template:
        require(levels.new_level_from_template(target, template), 'Could not create level: ' + target)
        mark_changed(target)
    else:
        current = editor.get_editor_world()
        if not current or asset_package_path(current.get_path_name()) != target:
            require(levels.load_level(target), 'Could not load level: ' + target)
    world = editor.get_editor_world()
    path = world.get_path_name() if world else ''
    require(asset_package_path(path) == target, 'Unexpected active world after level.open: ' + path)
    return {'world': path, 'created': bool(template)}


def execute_spawn_actor(arguments):
    level_path = arguments.get("level", "current")
    if level_path != "current":
        level_path = validate_game_path(level_path)
        loaded = unreal.get_editor_subsystem(unreal.LevelEditorSubsystem).load_level(level_path)
        require(loaded, "Could not load level: " + level_path)

    class_path = arguments.get("class")
    source_path = arguments.get('asset')
    source_asset = None
    actor_class = None
    if source_path:
        source_path = validate_read_asset_path(source_path)
        source_asset = unreal.load_asset(source_path)
        require(source_asset is not None, 'Placeable asset not found: ' + source_path, 'asset_not_found')
    else:
        actor_class = load_unreal_class(class_path)
    transform = arguments.get("transform", {})
    location = make_vector(transform.get("location"), [0.0, 0.0, 0.0])
    rotation = make_rotator(transform.get("rotation"))
    scale = make_vector(transform.get("scale"), [1.0, 1.0, 1.0])
    actor_label = arguments.get("actor_label")
    actor_name = arguments.get("actor_name")
    tags = arguments.get("tags")
    mode = arguments.get("conflict_mode")
    if mode is not None and (actor_label or actor_name):
        mode = conflict_mode(arguments)
        actors = unreal.get_editor_subsystem(unreal.EditorActorSubsystem).get_all_level_actors()
        matches = [
            candidate for candidate in actors
            if (actor_name and candidate.get_name() == actor_name)
            or (actor_label and candidate.get_actor_label() == actor_label)
        ]
        require(len(matches) <= 1, "Actor reference is ambiguous: " + str(actor_name or actor_label), "conflict")
        if matches:
            require(mode != "fail", "Actor already exists: " + str(actor_name or actor_label), "conflict")
            actor = matches[0]
            require((not actor_name or actor.get_name() == actor_name)
                    and (not actor_label or actor.get_actor_label() == actor_label),
                    "Existing actor does not match all supplied identity fields", "conflict")
            if source_asset is not None:
                actual_mesh = actor_record(actor).get('static_mesh')
                require(actual_mesh and asset_package_path(actual_mesh) == asset_package_path(source_path),
                        'Cannot verify that existing actor uses requested source asset', 'type_mismatch')
            else:
                require(actor.get_class().get_path_name() == class_path, "Existing actor class does not match: " + class_path, "type_mismatch")
            if mode == "update":
                mark_changed(actor)
                actor.set_actor_location_and_rotation(location, rotation, False, False)
                actor.set_actor_scale3d(scale)
                if tags is not None:
                    actor.set_editor_property("tags", tags)
            elif tags is not None:
                require({str(tag).casefold() for tag in actor.tags} == {tag.casefold() for tag in tags},
                        "Existing actor tags differ from the requested tags", "conflict")
            return {
                "actor_name": actor.get_name(),
                "actor_label": actor.get_actor_label(),
                "class": actor.get_class().get_path_name(),
                **({'source_asset': object_path(source_asset), 'source_asset_class': source_asset.get_class().get_path_name()} if source_asset is not None else {}),
                "created": False,
                "reused": True,
                "updated": mode == "update",
            }
    subsystem = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    actor = (subsystem.spawn_actor_from_object(source_asset, location, rotation) if source_asset is not None
             else subsystem.spawn_actor_from_class(actor_class, location, rotation))
    require(actor is not None, "Could not spawn actor")
    mark_changed(actor)
    actor.set_actor_scale3d(scale)
    actor.set_actor_label(
        arguments.get("actor_label", arguments.get("actor_name", actor.get_name()))
    )
    if tags is not None:
        actor.set_editor_property("tags", tags)
    mark_changed(actor)
    return {
        "actor_name": actor.get_name(),
        "actor_label": actor.get_actor_label(),
        "class": actor.get_class().get_path_name(),
        **({'source_asset': object_path(source_asset), 'source_asset_class': source_asset.get_class().get_path_name()} if source_asset is not None else {}),
        "created": True,
        "reused": False,
        "updated": False,
    }


def get_or_create_primitive_material(color_values, metallic=0.1, roughness=0.5):
    base_color = make_linear_color(color_values, [0.5, 0.5, 0.5, 1.0])
    metallic = float(0.1 if metallic is None else metallic)
    roughness = float(0.5 if roughness is None else roughness)
    require(0.0 <= metallic <= 1.0, "metallic must be between 0 and 1")
    require(0.0 <= roughness <= 1.0, "roughness must be between 0 and 1")
    rgba = [round(float(base_color.r), 4), round(float(base_color.g), 4),
            round(float(base_color.b), 4), round(float(base_color.a), 4)]
    if not hasattr(unreal, "EditorAssetLibrary") or not hasattr(unreal, "AssetToolsHelpers"):
        return types.SimpleNamespace(_base_color=rgba, _metallic=metallic, _roughness=roughness), rgba
    folder = "/Game/HarnessGenerated/Materials"
    if not unreal.EditorAssetLibrary.does_directory_exist(folder):
        require(unreal.EditorAssetLibrary.make_directory(folder), "Could not create directory: " + folder)
    master_name = "M_PrimitiveMaster"
    master_path = folder + "/" + master_name
    master = unreal.load_asset(master_path) if unreal.EditorAssetLibrary.does_asset_exist(master_path) else None
    if master is None:
        master = unreal.AssetToolsHelpers.get_asset_tools().create_asset(
            master_name, folder, unreal.Material, unreal.MaterialFactoryNew()
        )
        require(master is not None, "Could not create Material: " + master_path)
        mark_changed(master)
        configure_simple_material(
            master,
            {"base_color": [0.5, 0.5, 0.5, 1.0], "metallic": 0.1, "roughness": 0.5},
            clear_existing=False,
        )
        mark_changed(master)
    tag = "{:04d}_{:04d}_{:04d}_{:04d}_m{:02d}_r{:02d}".format(
        int(round(base_color.r * 10000)),
        int(round(base_color.g * 10000)),
        int(round(base_color.b * 10000)),
        int(round(base_color.a * 10000)),
        int(round(metallic * 100)),
        int(round(roughness * 100)),
    )
    inst_name = "MI_Prim_" + tag
    inst_path = folder + "/" + inst_name
    instance = unreal.load_asset(inst_path) if unreal.EditorAssetLibrary.does_asset_exist(inst_path) else None
    if instance is None:
        instance = unreal.AssetToolsHelpers.get_asset_tools().create_asset(
            inst_name, folder, unreal.MaterialInstanceConstant, unreal.MaterialInstanceConstantFactoryNew()
        )
        require(instance is not None, "Could not create Material Instance: " + inst_path)
        mark_changed(instance)
        editing = unreal.MaterialEditingLibrary
        editing.set_material_instance_parent(instance, master)
        editing.set_material_instance_vector_parameter_value(instance, unreal.Name("BaseColor"), base_color)
        editing.set_material_instance_scalar_parameter_value(instance, unreal.Name("Metallic"), metallic)
        editing.set_material_instance_scalar_parameter_value(instance, unreal.Name("Roughness"), roughness)
        if hasattr(editing, "update_material_instance"):
            editing.update_material_instance(instance)
        mark_changed(instance)
    return instance, rgba


def execute_create_primitive(arguments):
    shape = arguments['shape']
    source = _CONTRACT['PRIMITIVE_ASSETS'][shape]
    existing_material = None
    if 'material' in arguments:
        material_path = validate_read_asset_path(arguments['material'])
        existing_material = unreal.load_asset(material_path)
        require(existing_material is not None, 'Material not found: ' + material_path, 'asset_not_found')
        require(isinstance(existing_material, unreal.MaterialInterface),
                'Asset is not a Material Interface: ' + material_path, 'type_mismatch')
    result = execute_spawn_actor({'asset': source, 'actor_label': arguments['actor_label'],
                                  'transform': arguments.get('transform', {}),
                                  'conflict_mode': arguments.get('conflict_mode', 'fail')})
    result['primitive'] = shape
    need_material = existing_material is not None or any(k in arguments for k in ('color', 'metallic', 'roughness'))
    need_attach = 'attach_to' in arguments
    if result.get('reused') and not result.get('updated'):
        actor = find_level_actor({'actor_name': result['actor_name']})
        component = getattr(actor, 'static_mesh_component', None)
        if need_material:
            require(existing_material is not None and component is not None
                    and object_path(component.get_material(0)) == object_path(existing_material),
                    'Reuse cannot modify or establish the requested appearance; use conflict_mode update', 'conflict')
            result['material'] = object_path(existing_material)
        if need_attach:
            parent = actor.get_attach_parent_actor() if hasattr(actor, 'get_attach_parent_actor') else None
            require(parent is not None and parent.get_actor_label() == arguments['attach_to'],
                    'Reuse cannot modify the parent; use conflict_mode update', 'conflict')
            result['attach_to'] = parent.get_actor_label()
        return result
    if need_material or need_attach:
        actor = find_level_actor({'actor_name': result['actor_name']})
        if need_material:
            material = existing_material
            if material is None:
                material, rgba = get_or_create_primitive_material(
                    arguments.get('color', [0.5, 0.5, 0.5, 1.0]),
                    arguments.get('metallic', 0.1),
                    arguments.get('roughness', 0.5),
                )
            component = getattr(actor, 'static_mesh_component', None)
            if need_material:
                require(component is not None and hasattr(component, 'set_material'),
                        'Primitive actor has no editable mesh material slot', 'type_mismatch')
            if existing_material is not None and result.get('reused') and not result.get('updated'):
                require(object_path(component.get_material(0)) == object_path(existing_material),
                        'Existing primitive has a different material in slot 0', 'conflict')
            elif component is not None and hasattr(component, 'set_material'):
                mark_changed(actor)
                component.set_material(0, material)
            if existing_material is None:
                try:
                    actor._primitive_color = rgba
                except AttributeError:
                    pass
                result['color'] = rgba
                result['generated_material'] = object_path(material)
            else:
                result['material'] = object_path(material)
        if need_attach:
            parent_label = arguments['attach_to']
            parent = find_level_actor({'actor_label': parent_label})
            require(parent.get_path_name() != actor.get_path_name(), 'Actor cannot attach to itself')
            if hasattr(actor, 'attach_to_actor') and hasattr(unreal, 'AttachmentRule'):
                rule = unreal.AttachmentRule.KEEP_WORLD
                require(actor.attach_to_actor(parent, unreal.Name('None'), rule, rule, rule, False) is True,
                        'Unreal could not attach actor', 'attachment_failed')
            else:
                require(False, 'Attachment API is unavailable', 'api_unavailable')
            try:
                actor._attach_parent = parent
            except AttributeError:
                pass
            result['attach_to'] = parent.get_actor_label()
            mark_changed(actor)
    return result


def actor_collision_record(actor, component, mesh):
    """Optional native evidence. Unsupported queries never imply collision exists."""
    result = {}
    queries = [('actor_enabled', lambda: bool(actor.get_actor_enable_collision())),
               ('enabled', lambda: component.get_collision_enabled().name),
               ('pawn_response', lambda: component.get_collision_response_to_channel(
                   unreal.CollisionChannel.ECC_PAWN if hasattr(unreal.CollisionChannel, 'ECC_PAWN')
                   else unreal.CollisionChannel.PAWN).name.removeprefix('ECR_'))]
    if mesh is not None:
        queries.extend([
            ('simple_collision_count', lambda: int(unreal.get_editor_subsystem(
                unreal.StaticMeshEditorSubsystem).get_simple_collision_count(mesh))),
            ('trace_flag', lambda: mesh.get_editor_property('body_setup').get_editor_property('collision_trace_flag').name),
        ])
    for key, query in queries:
        try:
            value = query()
            if key == 'simple_collision_count' and value < 0:
                continue
            result[key] = value
        except Exception:
            # Different Engine versions expose different reflected methods.
            pass
    flag = result.get('trace_flag')
    if flag == 'CTF_USE_DEFAULT':
        try:
            flag = unreal.get_default_object(unreal.PhysicsSettings).get_editor_property(
                'default_shape_complexity').name
        except Exception:
            flag = None
    if flag and flag != 'CTF_USE_DEFAULT':
        result['effective_trace_flag'] = flag
    if mesh is not None:
        try:
            aggregate = mesh.get_editor_property('body_setup').get_editor_property('agg_geom')
            boxes = aggregate.get_editor_property('box_elems')
            others = [aggregate.get_editor_property(name) for name in (
                'sphere_elems', 'sphyl_elems', 'convex_elems', 'tapered_capsule_elems',
                'level_set_elems', 'skinned_level_set_elems')]
            if not any(len(elements) for elements in others):
                shapes = [{'center': vector_values(box.get_editor_property('center')),
                           'rotation': rotator_values(box.get_editor_property('rotation')),
                           'size': [float(box.get_editor_property(axis)) for axis in ('x', 'y', 'z')]}
                          for box in boxes]
                if all(all(math.isfinite(v) for field in shape.values() for v in field)
                       and all(v > 0 for v in shape['size']) for shape in shapes):
                    result['boxes'] = shapes
                    result['simple_collision_count'] = len(shapes)
        except Exception:
            # Missing reflected geometry is unknown, including older Engine APIs.
            pass
    return result


def actor_record(actor):
    result = {
        "name": actor.get_name(),
        "label": actor.get_actor_label(),
        "class": actor.get_class().get_path_name(),
        "path": actor.get_path_name(),
        "location": vector_values(actor.get_actor_location()),
        "rotation": rotator_values(actor.get_actor_rotation()),
        "scale": vector_values(actor.get_actor_scale3d()),
        "editor_hidden": bool(actor.is_hidden_ed()),
        "tags": [str(tag) for tag in getattr(actor, "tags", ())],
    }
    # Editor visibility is independent of the reflected in-game bHidden flag.
    if hasattr(actor, 'get_editor_property'):
        try:
            hidden = actor.get_editor_property('hidden')
            if isinstance(hidden, bool):
                result['hidden'] = hidden
        except (AttributeError, RuntimeError, TypeError, ValueError):
            pass
    if hasattr(actor, 'get_actor_bounds'):
        origin, extent = actor.get_actor_bounds(False)
        result['bounds'] = {'origin': vector_values(origin), 'extent': vector_values(extent)}
    parent = actor.get_attach_parent_actor() if hasattr(actor, 'get_attach_parent_actor') else getattr(actor, '_attach_parent', None)
    if parent is None and hasattr(actor, '_attach_parent'):
        parent = getattr(actor, '_attach_parent', None)
    if parent is not None and hasattr(parent, 'get_actor_label'):
        parent_label = parent.get_actor_label()
        if parent_label:
            result['attach_to'] = parent_label
    component = getattr(actor, 'static_mesh_component', None)
    mesh = component.get_editor_property('static_mesh') if component is not None else None
    collision = actor_collision_record(actor, component, mesh)
    if collision:
        result['collision'] = collision
    if component is not None:
        if mesh is not None:
            result['static_mesh'] = object_path(mesh)
            for shape, source in _CONTRACT['PRIMITIVE_ASSETS'].items():
                if asset_package_path(result['static_mesh']) == asset_package_path(source):
                    result['primitive'] = shape
                    break
        material = component.get_material(0) if hasattr(component, 'get_material') else None
        if hasattr(component, 'get_material'):
            result['material'] = object_path(material) if material is not None else None
            if hasattr(component, 'get_num_materials'):
                result['materials'] = [
                    object_path(value) if value is not None else None
                    for value in (component.get_material(slot) for slot in range(component.get_num_materials()))
                ]
        if material is not None:
            for field, parameter in (('metallic', 'Metallic'), ('roughness', 'Roughness')):
                if hasattr(material, '_' + field):
                    result[field] = float(getattr(material, '_' + field))
                elif hasattr(unreal, 'MaterialEditingLibrary'):
                    try:
                        editing = unreal.MaterialEditingLibrary
                        if hasattr(unreal, 'MaterialInstanceConstant') and isinstance(material, unreal.MaterialInstanceConstant):
                            value = editing.get_material_instance_scalar_parameter_value(material, unreal.Name(parameter))
                        else:
                            value = editing.get_material_default_scalar_parameter_value(material, unreal.Name(parameter))
                        result[field] = float(value)
                    except Exception:
                        pass
            if hasattr(material, '_base_color'):
                result['color'] = list(material._base_color)
            elif hasattr(unreal, 'MaterialEditingLibrary'):
                editing = unreal.MaterialEditingLibrary
                try:
                    names = [str(p) for p in editing.get_vector_parameter_names(material)]
                    if 'BaseColor' in names:
                        if hasattr(unreal, 'MaterialInstanceConstant') and isinstance(material, unreal.MaterialInstanceConstant):
                            c = editing.get_material_instance_vector_parameter_value(material, unreal.Name('BaseColor'))
                        else:
                            c = editing.get_material_default_vector_parameter_value(material, unreal.Name('BaseColor'))
                        result['color'] = [round(float(c.r), 4), round(float(c.g), 4), round(float(c.b), 4), round(float(c.a), 4)]
                except Exception:
                    pass
    if 'color' not in result and hasattr(actor, '_primitive_color'):
        result['color'] = list(actor._primitive_color)
    return result


def execute_raycast(arguments):
    editor = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem)
    world = editor.get_editor_world()
    require(world is not None, 'No editor world is available', 'world_not_found')
    start = make_vector(arguments['start'], [0, 0, 0])
    end = make_vector(arguments['end'], [0, 0, 0])
    hit = unreal.SystemLibrary.line_trace_single(
        world, start, end, unreal.TraceTypeQuery.TRACE_TYPE_QUERY1,
        bool(arguments.get('trace_complex', False)), [], unreal.DrawDebugTrace.NONE, True,
    )
    if hit is None:
        return {'hit': False}
    # BreakHitResult exposes FHitResult data through Unreal's Python wrapper.
    # In UE 5.8 the first ten outputs end with HitActor; later outputs may grow.
    fields = hit.to_tuple()
    if not fields[0]:
        return {'hit': False}
    result = {'hit': True, 'location': vector_values(fields[5]),
              'normal': vector_values(fields[7]), 'distance': float(fields[3])}
    actor = fields[9]
    if actor is not None:
        result['actor_path'] = object_path(actor)
        if hasattr(actor, 'get_actor_label'):
            result['actor_label'] = actor.get_actor_label()
    return result


def execute_inspect_level(arguments):
    actors = unreal.get_editor_subsystem(unreal.EditorActorSubsystem).get_all_level_actors()
    if "actor_path" in arguments:
        actors = [actor for actor in actors if actor.get_path_name() == arguments["actor_path"]]
    if "actor_label" in arguments:
        actors = [actor for actor in actors if actor.get_actor_label() == arguments["actor_label"]]
    if "tag" in arguments:
        actors = [actor for actor in actors if actor.actor_has_tag(arguments["tag"])]
    query = str(arguments.get("query", "")).lower().strip()
    class_path = arguments.get("class")
    selected_only = bool(arguments.get("selected_only", False))
    if selected_only:
        selected = unreal.get_editor_subsystem(unreal.EditorActorSubsystem).get_selected_level_actors()
        selected_paths = {actor.get_path_name() for actor in selected}
        actors = [actor for actor in actors if actor.get_path_name() in selected_paths]
    if query:
        actors = [
            actor for actor in actors
            if query in actor.get_name().lower() or query in actor.get_actor_label().lower()
        ]
    if class_path:
        actors = [actor for actor in actors if actor.get_class().get_path_name() == class_path]
    limit = int(arguments.get("limit", 500))
    require(1 <= limit <= 5000, "limit must be between 1 and 5000")
    total = len(actors)
    return {
        "total": total,
        "truncated": total > limit,
        "actors": [actor_record(actor) for actor in actors[:limit]],
    }


def find_level_actor(arguments):
    name = arguments.get("actor_name")
    label = arguments.get("actor_label")
    path = arguments.get("actor_path")
    if arguments.get("expected_world"):
        world = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem).get_editor_world()
        require(world is not None and object_path(world) == arguments["expected_world"],
                "The inspected editor world is no longer current", "world_conflict")
    require(name or label or path, "Provide actor_name, actor_label or actor_path")
    actors = unreal.get_editor_subsystem(unreal.EditorActorSubsystem).get_all_level_actors()
    matches = [
        actor for actor in actors
        if (not name or actor.get_name() == name) and (not label or actor.get_actor_label() == label)
        and (not path or actor.get_path_name() == path)
    ]
    require(matches, "Actor not found: " + str(name or label))
    require(len(matches) == 1, "Actor reference is ambiguous: " + str(name or label))
    return matches[0]


def execute_set_actor_transform(arguments):
    actor = find_level_actor(arguments)
    transform = arguments.get("transform", {})
    location = make_vector(transform.get("location"), vector_values(actor.get_actor_location()))
    rotation = make_rotator(transform.get("rotation", rotator_values(actor.get_actor_rotation())))
    scale = make_vector(transform.get("scale"), vector_values(actor.get_actor_scale3d()))
    mark_changed(actor)
    actor.set_actor_location_and_rotation(location, rotation, False, False)
    actor.set_actor_scale3d(scale)
    return actor_record(actor)


def execute_delete_actor(arguments):
    path = arguments["actor_path"]
    subsystem = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
    matches = [actor for actor in subsystem.get_all_level_actors() if actor.get_path_name() == path]
    require(len(matches) == 1, "Expected one loaded actor at " + path, "actor_not_unique")
    actor = matches[0]
    label = actor.get_actor_label()
    require(subsystem.destroy_actor(actor) is True, "Unreal could not delete " + path, "actor_delete_failed")
    mark_changed(path)
    return {"actor_path": path, "actor_label": label, "deleted": True}


def execute_set_actor_property(arguments):
    actor = find_level_actor(arguments)
    property_name = validate_name(arguments["property"])
    mark_changed(actor)
    actor.set_editor_property(property_name, arguments["value"])
    return {"actor": actor.get_path_name(), "property": property_name}


def inspect_world_mode(world, settings):
    mode = settings.get_editor_property("default_game_mode")
    pawn = unreal.get_default_object(mode).get_editor_property("default_pawn_class") if mode else None
    return {"world": object_path(world), "game_mode": object_path(mode), "default_pawn": object_path(pawn)}


def execute_inspect_level_gameplay(arguments):
    editor = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem)
    world = editor.get_editor_world()
    require(world is not None, "No editor world is loaded", "world_unavailable")
    return inspect_world_mode(world, world.get_world_settings())


def execute_set_game_mode(arguments):
    editor = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem)
    require(editor.get_game_world() is None, "Stop Play before changing the level GameMode", "play_active")
    world = editor.get_editor_world()
    require(world is not None and object_path(world) == arguments["world"],
            "The inspected editor world is no longer current", "world_conflict")
    settings = world.get_world_settings()
    current = object_path(settings.get_editor_property("default_game_mode"))
    requested = arguments["game_mode"]
    if current == requested:
        return inspect_world_mode(world, settings)
    require(current == arguments["expected_mode"], "GameMode changed since inspection", "game_mode_conflict")
    mode = load_unreal_class(requested) if requested is not None else None
    if mode is not None:
        require(unreal.MathLibrary.class_is_child_of(mode, unreal.GameModeBase.static_class()),
                "Requested class must derive from GameModeBase", "invalid_game_mode")
    mark_changed(settings)
    settings.set_editor_property("default_game_mode", mode)
    return inspect_world_mode(world, settings)


def execute_inspect_play_gameplay(arguments):
    editor = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem)
    world = editor.get_game_world()
    require(world is not None, "No active Play world", "play_inactive")
    statics = unreal.GameplayStatics
    mode = statics.get_game_mode(world)
    controller = statics.get_player_controller(world, 0)
    pawn = statics.get_player_pawn(world, 0)
    return {"world": object_path(world), "game_mode": object_path(mode.get_class()) if mode else None,
            "controller": object_path(controller.get_class()) if controller else None,
            "pawn": object_path(pawn.get_class()) if pawn else None}


DEFERRED_PLAY = []


def editor_world_path(play_world_path):
    folder, separator, name = play_world_path.rpartition("/")
    return folder + separator + re.sub(r"^UEDPIE_\d+_", "", name)


def find_play_actor(world, selector):
    if "tag" in selector:
        tag = selector["tag"]
        matches = unreal.GameplayStatics.get_all_actors_with_tag(world, tag)
        require(len(matches) == 1, "Expected one Play actor with tag " + tag, "actor_not_unique")
        return matches[0]

    path = selector["actor_path"]
    play_path = object_path(world)
    source = editor_world_path(play_path)
    if not path.startswith(source + ":"):
        # Loaded sublevels have their own package. Restrict lookup to this PIE world.
        matches = [actor for actor in unreal.GameplayStatics.get_all_actors_of_class(world, unreal.Actor)
                   if editor_world_path(object_path(actor)) == path]
        require(matches, "Actor path is outside the tested editor world: " + path, "world_conflict")
        require(len(matches) == 1, "Ambiguous Play actor path: " + path, "actor_not_unique")
        return matches[0]
    actor = unreal.find_object(None, play_path + path[len(source):])
    require(isinstance(actor, unreal.Actor), "No Play actor for editor path " + path, "play_target_unavailable")
    return actor


def play_state_target(world, step):
    selector = step["target"]
    if isinstance(selector, dict):
        target = find_play_actor(world, selector)
    else:
        target = (unreal.GameplayStatics.get_player_pawn(world, 0) if selector == "pawn"
                  else unreal.GameplayStatics.get_game_mode(world))
    require(target is not None, "Play target unavailable", "play_target_unavailable")
    if "component_name" in step:
        components = [c for c in target.get_components_by_class(unreal.ActorComponent)
                      if c.get_name() == step["component_name"]]
        require(len(components) == 1, "Expected exactly one named Play component", "component_not_found")
        target = components[0]
    return target


def observe_play_state(world, specification):
    target = play_state_target(world, specification)
    values = {}
    for name in specification["properties"]:
        actual = target.get_editor_property(name)
        if isinstance(actual, (unreal.Name, unreal.Text)):
            actual = str(actual)
        require(actual is None or type(actual) in (bool, int, float, str),
                "State checks require scalar properties", "unsupported_play_property")
        require(type(actual) is not float or math.isfinite(actual), "Nonfinite state property", "unsupported_play_property")
        values[name] = actual
    expected = specification["properties"]
    passed = all((type(values[k]) is type(v) or
                  (type(values[k]) in (int, float) and type(v) in (int, float))) and values[k] == v
                 for k, v in expected.items())
    return dict(target=object_path(target), properties=values, expected=expected, passed=passed)


def observe_play_widget(world, step):
    cls = unreal.load_class(None, step["widget_class"])
    require(cls is not None and isinstance(unreal.get_default_object(cls), unreal.UserWidget),
            "Expected a UserWidget generated class", "invalid_widget_class")
    widgets = unreal.WidgetLibrary.get_all_widgets_of_class(world, cls, False)
    candidates = []
    for owner in widgets:
        widget = unreal.UnrealCodexBehavior.find_named_widget(owner, step["widget_name"])
        if widget is not None:
            candidates.append((owner, widget))
    if not candidates:
        return dict(kind="assert_widget", passed=False, actual={"found": False})
    require(len(candidates) == 1, "Expected exactly one matching runtime widget", "widget_not_unique")
    owner, widget = candidates[0]
    actual = {}
    if "text" in step:
        require(hasattr(widget, "get_text"), "Widget has no readable text", "widget_text_unavailable")
        actual["text"] = str(widget.get_text())
    if "visibility" in step:
        visibility = widget.get_visibility()
        names = {"VISIBLE": "Visible", "COLLAPSED": "Collapsed", "HIDDEN": "Hidden",
                 "HIT_TEST_INVISIBLE": "HitTestInvisible", "SELF_HIT_TEST_INVISIBLE": "SelfHitTestInvisible"}
        actual["visibility"] = next((name for key, name in names.items()
                                    if visibility == getattr(unreal.SlateVisibility, key)), str(visibility))
    if "in_viewport" in step:
        actual["in_viewport"] = bool(owner.is_in_viewport())
    return dict(kind="assert_widget", target=object_path(widget), actual=actual,
                passed=all(value == step[key] for key, value in actual.items()))


def observe_play_step(world, step, previous):
    statics = unreal.GameplayStatics
    pawn = statics.get_player_pawn(world, 0)
    kind = step["kind"]
    if kind in {"assert_state", "wait_state"}:
        return dict(kind=kind, **observe_play_state(world, step))
    if kind == "assert_widget":
        return observe_play_widget(world, step)
    if kind == "move_pawn":
        require(pawn is not None, "Local player no longer possesses a Pawn", "pawn_unavailable")
        location = unreal.Vector(*step["location"])
        require(pawn.teleport(location, pawn.get_actor_rotation()), "Unreal could not move the Pawn", "move_failed")
        return {"kind": kind, "location": vector_values(pawn.get_actor_location()), "passed": True}

    if kind in {"release_pawn", "repossess_pawn"}:
        controller = statics.get_player_controller(world, 0)
        require(controller is not None and controller.has_authority(), "Possession tests require a local authoritative controller", "controller_unavailable")
        if kind == "release_pawn":
            require(pawn is not None, "No possessed Pawn to release", "pawn_unavailable")
            identity = object_path(pawn)
            controller.un_possess()
            passed = statics.get_player_pawn(world, 0) is None
        else:
            release = next((r for r in reversed(previous) if r["kind"] == "release_pawn"), None)
            require(release and pawn is None, "No released Pawn or another Pawn has taken control", "pawn_changed")
            identity = release["pawn"]
            matches = [actor for actor in statics.get_all_actors_of_class(world, unreal.Pawn)
                       if object_path(actor) == identity]
            require(len(matches) == 1 and matches[0].get_controller() is None,
                    "Released Pawn unavailable or now controlled", "pawn_changed")
            controller.possess(matches[0])
            passed = statics.get_player_pawn(world, 0) == matches[0]
        return {"kind": kind, "pawn": identity, "passed": passed}

    if kind in {"input_action", "assert_mapping_context"}:
        subsystem_type = getattr(unreal, "EnhancedInputLocalPlayerSubsystem", None)
        require(subsystem_type is not None, "Enhanced Input is unavailable", "input_unavailable")
        controller = statics.get_player_controller(world, 0)
        library = unreal.get_default_object(load_unreal_class("/Script/Engine.SubsystemBlueprintLibrary"))
        subsystem = library.call_method("GetLocalPlayerSubSystemFromPlayerController",
                                        args=(controller, subsystem_type.static_class()))
        require(subsystem is not None, "The local player has no Enhanced Input subsystem", "input_unavailable")
        if kind == "assert_mapping_context":
            context = unreal.load_asset(validate_game_path(asset_package_path(step["asset"])))
            require(isinstance(context, unreal.InputMappingContext), "Expected an Input Mapping Context", "invalid_input_context")
            priority = subsystem.has_mapping_context(context)
            # Unreal Python projects a bool return with an out parameter to
            # the out value on success and None on failure. Priority 0 is valid.
            active = priority if type(priority) is bool else priority is not None
            return {"kind": kind, "asset": object_path(context), "active": active,
                    "priority": priority, "passed": active == step["active"]}
        require(pawn is not None, "Local player no longer possesses a Pawn", "pawn_unavailable")
        action = unreal.load_asset(validate_read_asset_path(step["asset"]))
        require(isinstance(action, unreal.InputAction), "Expected an existing Enhanced Input Action asset", "invalid_input_action")
        origin = vector_values(pawn.get_actor_location())
        subsystem.inject_input_vector_for_action(action, unreal.Vector(*step["value"]), [], [])
        return {"kind": kind, "asset": object_path(action), "value": step["value"],
                "pawn": object_path(pawn), "origin": origin, "passed": True}

    if kind == "assert_pawn_displacement":
        baseline = next((item for item in reversed(previous) if item["kind"] in {"input_action", "move_pawn"}), None)
        require(baseline is not None and baseline["kind"] == "input_action",
                "Displacement requires a preceding input_action without an intervening move_pawn", "missing_input_baseline")
        require(pawn is not None and object_path(pawn) == baseline["pawn"],
                "The local player's Pawn changed after input", "pawn_changed")
        position = vector_values(pawn.get_actor_location())
        dx, dy, dz = [current - start for current, start in zip(position, baseline["origin"])]
        axis = step["axis"]
        actual = {"horizontal": math.hypot(dx, dy), "z": dz, "distance": math.hypot(dx, dy, dz)}[axis]
        return {"kind": kind, "axis": axis, "minimum": step["minimum"], "actual": actual,
                "passed": actual >= step["minimum"]}

    selector = step["target"] if kind != "assert_overlap" else {
        key: step[key] for key in ("tag", "actor_path") if key in step}
    if isinstance(selector, dict):
        target = find_play_actor(world, selector)
    else:
        target = pawn if selector == "pawn" else statics.get_game_mode(world)
        require(target is not None, "Play target is unavailable: " + selector, "play_target_unavailable")

    if kind in {"capture_transform", "assert_transform_delta"}:
        identity = object_path(target)
        position = vector_values(target.get_actor_location())
        rotation = rotator_values(target.get_actor_rotation())
        if kind == "capture_transform":
            return {"kind": kind, "target": identity, "location": position, "rotation": rotation, "passed": True}
        baseline = next((item for item in reversed(previous) if item['kind'] == 'capture_transform'
                         and item['target'] == identity), None)
        require(baseline is not None, "Capture the same actor transform first", "missing_transform_baseline")
        dx, dy, dz = [v-b for v, b in zip(position, baseline['location'])]
        delta = dict(zip(('pitch', 'yaw', 'roll'), ((v-b+180) % 360-180
                                                    for v, b in zip(rotation, baseline['rotation']))))
        delta.update(x=dx, y=dy, z=dz, horizontal=math.hypot(dx, dy), distance=math.hypot(dx, dy, dz))
        actual = delta[step['axis']]
        return {'kind': kind, 'target': identity, 'axis': step['axis'], 'actual': actual,
                'expected': step['value'], 'operator': step['operator'],
                'passed': actual >= step['value'] if step['operator'] == 'gte' else actual <= step['value']}
    if kind == "assert_overlap":
        require(pawn is not None, "Local player no longer possesses a Pawn", "pawn_unavailable")
        actual = target.is_overlapping_actor(pawn)
    else:
        actual = target.get_editor_property(step["property"])
        require(actual is None or type(actual) in (bool, int, float, str),
                "Play assertions require a scalar property", "unsupported_play_property")
        require(not isinstance(actual, float) or math.isfinite(actual),
                "Play property is not a finite number", "unsupported_play_property")
    if kind in {"capture_property", "assert_property_delta"}:
        require(type(actual) in (int, float), "Play property deltas require a number", "unsupported_play_property")
        identity = {"target": object_path(target), "property": step["property"]}
        if kind == "capture_property":
            return {"kind": kind, **identity, "actual": actual, "passed": True}
        baseline = next((item for item in reversed(previous) if item["kind"] == "capture_property"
                         and all(item[key] == value for key, value in identity.items())), None)
        require(baseline is not None, "Capture the same actor and property before comparing its change",
                "missing_property_baseline")
        delta = actual - baseline["actual"]
        require(not isinstance(delta, float) or math.isfinite(delta),
                "Play property delta is not a finite number", "unsupported_play_property")
        expected = step["value"]
        operator = step["operator"]
        return {"kind": kind, **identity, "before": baseline["actual"], "after": actual, "actual": delta,
                "expected": expected, "operator": operator,
                "passed": delta >= expected if operator == "gte" else delta <= expected}
    expected = step["equals"]
    passed = actual == expected and isinstance(actual, bool) == isinstance(expected, bool)
    return {"kind": kind, "target": object_path(target), "expected": expected, "actual": actual, "passed": passed}


def advance_play_step(world, step, previous, state, now):
    """Advance once per Slate tick. Preserve the initial input origin across held frames."""
    started = state.setdefault('started', now)
    elapsed = now - started
    if step['kind'] == 'invoke_event':
        if 'stimulus' not in state:
            target = play_state_target(world, step)
            bridge = getattr(unreal, "UnrealCodexBehavior", None)
            require(bridge is not None, "Play event bridge unavailable", "api_unavailable")
            reply = json.loads(bridge.invoke_play_event(target, step['event'], json.dumps(step.get('arguments', {}))))
            require(reply.get('success') is True, reply.get('error', 'Play event failed'), "play_event_failed")
            state['stimulus'] = reply
        effects = [observe_play_state(world, item) for item in step['effects']]
        passed = all(item['passed'] for item in effects)
        if 'accepted' in step:
            passed = passed and state['stimulus'].get('accepted') is step['accepted']
        observation = dict(kind='invoke_event', event=step['event'], stimulus=state['stimulus'],
                           effects=effects, passed=passed)
        return observation if passed or elapsed >= step.get('timeout', 2) else None
    if step['kind'] == 'wait':
        return {'kind': 'wait', 'seconds': elapsed, 'passed': True} if elapsed >= step['seconds'] else None
    if step['kind'] == 'input_action':
        if 'input' in state and elapsed >= step.get('duration', 0):
            return dict(state['input'], duration=elapsed)
        observation = observe_play_step(world, step, previous)
        initial = state.setdefault('input', observation)
        require(initial['pawn'] == observation['pawn'], 'Possession changed during input', 'pawn_changed')
        for action in step.get('concurrent', []):
            observe_play_step(world, dict(action, kind='input_action'), previous)
        if step.get('concurrent'):
            initial['concurrent'] = step['concurrent']
        return None if 'duration' in step else initial
    observation = observe_play_step(world, step, previous)
    return observation if observation['passed'] or elapsed >= step.get('timeout', 2) else None


def verify_startup(command, result):
    args = command["arguments"]
    editor = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem)
    level = unreal.get_editor_subsystem(unreal.LevelEditorSubsystem)
    require(not level.is_in_play_in_editor() and editor.get_game_world() is None,
            "Stop the current Play session before testing", "play_active")
    require(object_path(editor.get_editor_world()) == args["world"],
            "The requested world is not current", "world_conflict")
    deadline = time.monotonic() + 15
    observed = {}
    error = None
    stopping = False
    steps = args.get("steps", [])
    step_results = []
    step_state = None

    def finish():
        unreal.unregister_slate_post_tick_callback(handle)
        DEFERRED_PLAY.clear()
        entry = {"id": command["id"], "action": command["action"], "success": error is None,
                 "data": observed, "changed_objects": []}
        if error is not None:
            entry.update(error=str(error), error_code=getattr(error, "code", "execution_failed"))
            result["success"] = False
            result["errors"].append(error_record(error, command["id"]))
        result["commands"].append(entry)
        write_result(result)

    def tick(delta):
        nonlocal deadline, observed, error, stopping, step_state
        if stopping:
            if not level.is_in_play_in_editor() and editor.get_game_world() is None:
                finish()
            elif time.monotonic() >= deadline:
                error = HarnessError("play_stop_timeout", "Unreal did not stop the test Play session")
                finish()
            return
        try:
            world = editor.get_game_world()
            if step_state is not None:
                require(object_path(world) == observed["world"], "The Play world ended or changed", "play_world_changed")
                require(time.monotonic() < deadline, 'Play scenario exceeded the execution limit', 'play_timeout')
                index = len(step_results)
                observation = advance_play_step(world, steps[index], step_results, step_state, time.monotonic())
                if observation is not None:
                    step_results.append({"index": index, **observation})
                    require(observation["passed"], f"Play step {index + 1} did not match its expected value",
                            "play_assertion_failed")
                    stopping = len(step_results) == len(steps)
                    step_state = {}
            elif world is not None:
                observed = execute_inspect_play_gameplay({})
                if observed["pawn"] is not None:
                    actual_world = editor_world_path(observed["world"])
                    require(actual_world == args["world"] and all(observed[k] == args[k] for k in ("game_mode", "pawn")),
                            "Play started with a different world, GameMode or Pawn", "startup_mismatch")
                    if steps:
                        observed["steps"] = step_results
                        step_state = {}
                        deadline = time.monotonic() + 95
                    else:
                        stopping = True
                elif time.monotonic() >= deadline:
                    raise HarnessError("play_start_timeout", "No local player possessed a Pawn before the deadline")
            elif time.monotonic() >= deadline:
                raise HarnessError("play_start_timeout", "Unreal did not start the test Play session")
        except Exception as exc:
            error = exc
            stopping = True
        if stopping:
            deadline = time.monotonic() + 5
            try:
                level.editor_request_end_play()
            except Exception as exc:
                error = HarnessError("play_stop_failed", str(exc))
                finish()

    handle = unreal.register_slate_post_tick_callback(tick)
    try:
        level.editor_request_begin_play()
    except Exception:
        unreal.unregister_slate_post_tick_callback(handle)
        raise
    DEFERRED_PLAY.append(handle)


def execute_save_project(arguments):
    if arguments.get("save_assets", False):
        require(arguments.get("asset_paths"), "Explicit asset_paths are required when save_assets is true", "save_scope_required")
    for path in arguments.get("asset_paths", []) if arguments.get("save_assets", False) else []:
        path = validate_game_path(asset_package_path(path))
        require(unreal.load_asset(path) is not None, "Asset not found: " + path, "asset_not_found")
    level_saved, assets_saved = False, False
    if arguments.get("save_level", not arguments.get("save_assets", False)):
        level_saved = unreal.get_editor_subsystem(unreal.LevelEditorSubsystem).save_current_level()
        require(level_saved is True, "Unreal could not save the current level", "save_failed")
    if arguments.get("save_assets", False):
        paths = arguments.get("asset_paths", [])
        paths = execute_asset_save({"assets": paths})["assets_saved"]
        assets_saved = True
    return {"level_saved": level_saved, "assets_saved": assets_saved,
            "asset_paths": paths if assets_saved else []}


def graph_bridge():
    bridge = getattr(unreal, "UnrealCodexGraphLibrary", None)
    require(
        bridge is not None,
        "UnrealCodexGraph plugin is not loaded. Install it, enable it, and restart Unreal Editor.",
    )
    return bridge


def parse_graph_result(raw_result):
    try:
        result = json.loads(str(raw_result))
    except (TypeError, ValueError) as error:
        raise RuntimeError("Invalid response from UnrealCodexGraph: " + str(error))
    require(isinstance(result, dict), "UnrealCodexGraph response must be an object")
    require(result.get("success") is True, result.get("error", "UnrealCodexGraph operation failed"))
    return result


def graph_alias_key(blueprint_path, graph_name, node_id):
    return (blueprint_path, graph_name, node_id)


def resolve_graph_node(blueprint_path, graph_name, node_reference):
    require(isinstance(node_reference, str) and node_reference, "Node reference must be a string")
    return GRAPH_NODE_ALIASES.get(
        graph_alias_key(blueprint_path, graph_name, node_reference),
        node_reference,
    )


def graph_position(arguments):
    position = arguments.get("position", [0.0, 0.0])
    require(isinstance(position, list) and len(position) == 2, "Position must contain [x, y]")
    return unreal.Vector2D(float(position[0]), float(position[1]))


def available_actions():
    actions = set(ACTION_HANDLERS)
    if not hasattr(unreal, 'UnrealCodexWidgets'):
        actions.difference_update({'blueprint.widget.create', 'blueprint.widget.inspect', 'blueprint.widget.edit'})
    if not hasattr(unreal, 'HarnessStateComponent'):
        actions.difference_update({'blueprint.state.configure', 'blueprint.state.inspect'})
    bridge = getattr(unreal, "UnrealCodexGraphLibrary", None)
    for method in ("add_event_input", "refresh_node"):
        if not callable(getattr(bridge, method, None)):
            actions.discard("blueprint.graph." + method)
    return sorted(actions)


def execute_system_capabilities(arguments):
    bridge = getattr(unreal, "UnrealCodexGraphLibrary", None)
    data = {
        "harness_version": HARNESS_VERSION,
        "engine_version": str(unreal.SystemLibrary.get_engine_version()),
        "graph_bridge_available": bridge is not None,
        "behavior_bridge_available": hasattr(unreal, "UnrealCodexBehavior"),
        "actions": available_actions(),
        "object_call_contracts": FUNCTION_POLICIES,
        "contract_version": _CONTRACT["CONTRACT_VERSION"],
        "contract_fingerprint": _CONTRACT["CONTRACT_FINGERPRINT"],
    }
    if hasattr(unreal, "UnrealEditorSubsystem"):
        import os
        editor = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem)
        if editor and editor.get_editor_world():
            data.update(editor_process=os.getpid(), editor_world=object_path(editor.get_editor_world()))
    if bridge is not None:
        data["graph_bridge"] = parse_graph_result(bridge.get_capabilities())
        if hasattr(unreal, 'HarnessStateComponent'):
            data['state_component'] = unreal.HarnessStateComponent.static_class().get_path_name()
        if hasattr(unreal, 'HarnessWidgetComponent'):
            data['widget_component'] = unreal.HarnessWidgetComponent.static_class().get_path_name()
        if hasattr(unreal, "ScopedInputMappingComponent"):
            data["scoped_input_component"] = unreal.ScopedInputMappingComponent.static_class().get_path_name()
    return data


def execute_describe_actions(arguments):
    return {
        "harness_version": HARNESS_VERSION,
        "actions": _CONTRACT["describe_contract"](available_actions()),
        "contract_version": _CONTRACT["CONTRACT_VERSION"],
        "contract_fingerprint": _CONTRACT["CONTRACT_FINGERPRINT"],
        "document_options": {
            "dry_run": "Validate and return the expanded execution plan without running commands",
            "recipes": "Expand declarative $repeat, $mirror, and $grid patterns before validation",
            "conflict_modes": sorted(CONFLICT_MODES),
        },
    }


def execute_graph_inspect(arguments):
    result = parse_graph_result(
        graph_bridge().inspect_graph(arguments["blueprint"], arguments.get("graph", "EventGraph"))
    )
    nodes = {node['guid']: node for node in result.get('nodes', [])}
    def identity(node):
        return {key: node[key] for key in ('function_name', 'owner_class', 'input_action') if node.get(key)}
    result['pins'] = [
        {'node_guid': node['guid'], 'node_title': node['title'], 'node_class': node['class'], **identity(node), **pin}
        for node in nodes.values() for pin in node.get('pins', [])]
    connections = []
    for node in nodes.values():
        for pin in node.get('pins', []):
            if pin['direction'] != 'output':
                continue
            for link in pin.get('linked_to', []):
                guid, separator, name = link.partition(':')
                if separator and guid in nodes:
                    destination = nodes[guid]
                    connections.append({
                        'from': {'guid': node['guid'], 'class': node['class'], 'title': node['title'], 'pin': pin['name'], **identity(node)},
                        'to': {'guid': guid, 'class': destination['class'], 'title': destination['title'], 'pin': name, **identity(destination)},
                    })
    result['connections'] = connections
    return result
def execute_graph_describe(arguments):
    return parse_graph_result(
        graph_bridge().describe_graph(arguments["blueprint"], arguments.get("graph", "EventGraph"))
    )


def execute_graph_search_functions(arguments):
    """Resolve reflected identities without loading assets or invoking the functions."""
    terms = set(re.findall(r'[\w]+', arguments['query'].casefold()))
    require(terms, 'Specify a function name or keyword')
    owner_filter = arguments.get('owner_class')
    matches = []
    for function in unreal.ObjectIterator(unreal.Function):
        name = function.get_name()
        folded = name.casefold()
        if not any(term in folded for term in terms):
            continue
        owner = function.get_outer()
        if not isinstance(owner, unreal.Class):
            continue
        path = owner.get_path_name()
        if not path.startswith(('/Script/', '/Game/')) or (owner_filter and owner_filter != path):
            continue
        matches.append((folded not in terms, name, path, function.get_path_name(), owner))
    matches.sort(key=lambda row: row[:4])
    offset = min(arguments.get('offset', 0), len(matches))
    limit = arguments.get('limit', 20)
    page = []
    for _, name, path, identity, owner in matches[offset:offset+limit]:
        record = {'owner_class': path, 'function': name, 'path': identity}
        # A Python wrapper signature is a hint, never a declaration of K2 pins.
        try:
            wrapper = unreal.get_type_from_class(owner)
            method = re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', name).lower()
            doc = getattr(getattr(wrapper, method, None), '__doc__', None)
            if doc and doc.strip():
                record['python_signature'] = doc.strip().splitlines()[0][:500]
        except (AttributeError, TypeError, RuntimeError):
            pass
        page.append(record)
    return {'matches': page, 'total': len(matches), 'offset': offset, 'has_more': offset + limit < len(matches)}


def execute_graph_search_nodes(arguments):
    require(isinstance(arguments.get("query", ""), str), "query must be a string")
    return parse_graph_result(
        graph_bridge().search_node_specs(
            arguments["blueprint"], arguments.get("graph", "EventGraph"), arguments.get("query", "")
        )
    )


def execute_graph_describe_node(arguments):
    require(isinstance(arguments.get("kind"), str) and arguments["kind"], "kind must be a non-empty string")
    return parse_graph_result(graph_bridge().describe_node_spec(arguments["kind"]))




def graph_mutation(method, blueprint_path, *arguments):
    bridge_method = getattr(graph_bridge(), method)
    # Native code may modify the Blueprint before returning an error or bad JSON.
    mark_changed(blueprint_path)
    return parse_graph_result(bridge_method(blueprint_path, *arguments))


def execute_graph_add_node(arguments):
    blueprint_path = arguments["blueprint"]
    graph_name = arguments.get("graph", "EventGraph")
    node_id = arguments["node_id"]
    node = arguments["node"]
    kind = node.get("kind")
    position = graph_position(arguments)
    require(isinstance(kind, str) and kind, "node.kind must be a non-empty string")
    result = graph_mutation("add_node",
        blueprint_path,
        graph_name,
        kind,
        json.dumps(node, ensure_ascii=False),
        position,
    )
    GRAPH_NODE_ALIASES[graph_alias_key(blueprint_path, graph_name, node_id)] = result["node_guid"]
    result["node_id"] = node_id
    return result


def execute_graph_add_event_input(arguments):
    blueprint = arguments["blueprint"]
    graph = arguments.get("graph", "EventGraph")
    node = resolve_graph_node(blueprint, graph, arguments["node"])
    return graph_mutation("add_event_input", blueprint, graph, node,
                          arguments["parameter_name"], arguments["parameter_type"])


def execute_graph_refresh_node(arguments):
    blueprint = arguments["blueprint"]
    graph = arguments.get("graph", "EventGraph")
    node = resolve_graph_node(blueprint, graph, arguments["node"])
    return graph_mutation("refresh_node", blueprint, graph, node)


def execute_graph_connect(arguments):
    blueprint_path = arguments["blueprint"]
    graph_name = arguments.get("graph", "EventGraph")
    source = arguments["from"]
    target = arguments["to"]
    result = graph_mutation("connect_pins",
            blueprint_path,
            graph_name,
            resolve_graph_node(blueprint_path, graph_name, source["node"]),
            source["pin"],
            resolve_graph_node(blueprint_path, graph_name, target["node"]),
            target["pin"],
    )
    return result


def execute_graph_set_pin_value(arguments):
    blueprint_path = arguments["blueprint"]
    graph_name = arguments.get("graph", "EventGraph")
    result = graph_mutation("set_pin_default_value",
            blueprint_path,
            graph_name,
            resolve_graph_node(blueprint_path, graph_name, arguments["node"]),
            arguments["pin"],
            str(arguments["value"]),
    )
    return result

def execute_graph_remove_node(arguments):
    blueprint_path = arguments["blueprint"]
    graph_name = arguments.get("graph", "EventGraph")
    result = graph_mutation("remove_node",
        blueprint_path, graph_name,
        resolve_graph_node(blueprint_path, graph_name, arguments.get("node", arguments.get("node_id")))
    )
    return result


def execute_graph_disconnect(arguments):
    blueprint_path = arguments["blueprint"]
    graph_name = arguments.get("graph", "EventGraph")
    source = arguments.get("from", {})
    target = arguments.get("to", {})
    all_links = arguments.get("all", False)
    require(isinstance(all_links, bool), "all must be a boolean")
    node = arguments.get("node")
    if all_links:
        require(isinstance(node, str), "node is required when all is true")
        from_node = resolve_graph_node(blueprint_path, graph_name, node)
        from_pin = arguments["pin"]
        to_node, to_pin = "", ""
    else:
        from_node = resolve_graph_node(blueprint_path, graph_name, source["node"])
        from_pin = source["pin"]
        to_node = resolve_graph_node(blueprint_path, graph_name, target["node"])
        to_pin = target["pin"]
    result = graph_mutation("disconnect_pins",
        blueprint_path, graph_name, from_node, from_pin, to_node, to_pin, all_links
    )
    return result


# Fixed stock bootstrap uses only native read adapters from the installed registry.
# Lambdas resolve actor_record after script initialization, without loading project code.
if register_stock_backends is not None:
    BACKEND_REGISTRY.change_callback = mark_changed
    register_stock_backends(BACKEND_REGISTRY, unreal, lambda actor: actor_record(actor))


def execute_backend_capabilities(arguments):
    return {"backends": BACKEND_REGISTRY.capabilities()}


def execute_backend_describe(arguments):
    backend_id = arguments.get("backend")
    require(isinstance(backend_id, str) and backend_id, "backend must be a non-empty string", "invalid_backend")
    return BACKEND_REGISTRY.describe(backend_id)


def execute_backend_operation(arguments):
    backend_id = arguments.get("backend")
    operation = arguments.get("operation")
    require(isinstance(backend_id, str) and backend_id, "backend must be a non-empty string", "invalid_backend")
    require(operation in BackendRegistry.OPERATIONS[2:], "Unsupported backend operation: " + str(operation), "unsupported_backend_operation")
    payload = arguments.get("payload", {})
    require(isinstance(payload, dict), "payload must be an object", "invalid_backend")
    return BACKEND_REGISTRY.invoke(backend_id, operation, payload)
def execute_project_state(arguments):
    packages = list(arguments.get("package_paths", []))
    saving = unreal.EditorLoadingAndSavingUtils
    dirty = sorted({p.get_name() for p in list(saving.get_dirty_content_packages()) + list(saving.get_dirty_map_packages())})
    registry = unreal.AssetRegistryHelpers.get_asset_registry()
    options = unreal.AssetRegistryDependencyOptions(include_soft_package_references=True, include_hard_package_references=True,
                                                   include_searchable_names=False, include_soft_management_references=False,
                                                   include_hard_management_references=False)
    dependencies = {path: sorted(str(p) for p in (registry.get_dependencies(path, options) or [])) for path in packages}
    world = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem).get_editor_world()
    return {"dirty_packages": dirty, "dependencies": dependencies, "complete": True,
            "world": world.get_path_name() if world else None}


ACTION_HANDLERS = {
    "system.capabilities": execute_system_capabilities,
    "system.describe_actions": execute_describe_actions,
    "object.describe": execute_object_describe,
    "object.describe_functions": execute_object_describe_functions,
    "object.call": execute_object_call,
    "object.inspect": execute_object_inspect,
    "object.set": execute_object_set,
    "content.create_folder": execute_create_folder,
    "content.list": execute_list_content,
    "asset.inspect": execute_inspect_asset,
    "asset.search": execute_asset_search,
    "asset.describe_types": execute_asset_describe_types,
    "asset.create": execute_asset_create,
    "asset.duplicate": execute_asset_duplicate,
    "asset.save": execute_asset_save,
    "material.create": execute_create_material,
    "material.inspect": execute_inspect_material,
    "material_instance.create": execute_create_material_instance,
    "material_instance.set_parameters": execute_set_material_instance_parameters,
    "blueprint.create": execute_create_blueprint,
    "blueprint.inspect": execute_inspect_blueprint,
    "graph.describe": execute_graph_describe,
    "backend.capabilities": execute_backend_capabilities,
    "backend.describe": execute_backend_describe,
    "backend.operation": execute_backend_operation,
    "graph.search_nodes": execute_graph_search_nodes,
    "graph.search_functions": execute_graph_search_functions,
    "graph.describe_node": execute_graph_describe_node,
    "blueprint.compile": execute_compile_blueprint,
    "blueprint.edit": execute_edit_blueprint,
    "blueprint.widget.create": execute_widget_create,
    "blueprint.widget.inspect": execute_widget_tree,
    "blueprint.widget.edit": execute_widget_tree,
    "blueprint.state.configure": execute_state_machine,
    "blueprint.state.inspect": execute_state_machine,
    "blueprint.graph.inspect": execute_graph_inspect,
    "blueprint.graph.add_node": execute_graph_add_node,
    "blueprint.graph.add_event_input": execute_graph_add_event_input,
    "blueprint.graph.refresh_node": execute_graph_refresh_node,
    "blueprint.graph.connect": execute_graph_connect,
    "blueprint.graph.set_pin_value": execute_graph_set_pin_value,
    "blueprint.graph.remove_node": execute_graph_remove_node,
    "blueprint.graph.disconnect": execute_graph_disconnect,
    "level.open": execute_open_level,
    "level.inspect": execute_inspect_level,
    "level.raycast": execute_raycast,
    "gameplay.inspect_level": execute_inspect_level_gameplay,
    "gameplay.set_mode": execute_set_game_mode,
    "gameplay.inspect_play": execute_inspect_play_gameplay,
    "gameplay.verify_startup": verify_startup,
    "level.spawn_actor": execute_spawn_actor,
    "level.create_primitive": execute_create_primitive,
    "level.set_actor_transform": execute_set_actor_transform,
    "level.delete_actor": execute_delete_actor,
    "level.set_actor_property": execute_set_actor_property,
    "project.inspect_state": execute_project_state,
    "project.save": execute_save_project,
    "recipe.validate": execute_recipe_validate,
    "recipe.execute": execute_recipe_execute,
}

MUTATING_ACTIONS = _CONTRACT["MUTATING_ACTIONS"]
ACTION_ARGUMENTS = _CONTRACT["ACTION_ARGUMENTS"]


def validate_document(document):
    _CONTRACT["validate_document"](document, expanded=True)
    return document["commands"]


def execute_command(command):
    global CURRENT_CHANGED_OBJECTS, RESULT_CONTEXT
    CURRENT_CHANGED_OBJECTS = []
    command_id = command.get("id")
    action = command.get("action")
    require(command_id, "Command does not contain an id")
    require(action, "Command does not contain an action")
    if command.get("condition") is not None and not evaluate_condition(command["condition"]):
        result = {"id": command_id, "action": action, "success": True, "skipped": True, "skip_reason": "condition_false", "data": {}, "changed_objects": []}
        RESULT_CONTEXT[command_id] = result
        return result
    handler = ACTION_HANDLERS.get(action)
    require(handler is not None, "Unsupported action: " + action)
    arguments = resolve_result_reference(command.get("arguments", {}))
    validate_action_arguments(action, arguments, allow_refs=False)
    log("Executing: " + command_id + " -> " + action)
    if _CONTRACT["is_mutating"](command) and action not in {"recipe.execute", "level.open"} and ACTIVE_RECIPE_TRANSACTION is None:
        transaction = unreal.ScopedEditorTransaction("Codex: " + action)
        try:
            data = handler(arguments)
        except Exception:
            transaction.cancel()
            raise
        finally:
            del transaction
    else:
        data = handler(arguments)
    result = {"id": command_id, "action": action, "success": True, "data": data, "changed_objects": list(CURRENT_CHANGED_OBJECTS)}
    if command.get("recipe_id"):
        result["recipe_id"] = command["recipe_id"]
    RESULT_CONTEXT[command_id] = result
    return result


def capture_camera_position(center, extent, azim, view=0):
    radius = max(math.sqrt(sum(v*v for v in extent)), 60.0)
    distance = max(160.0, 1.75 * radius)
    elevation = math.radians(55 if view == 1 else 22)
    azimuth = azim + (math.pi/2 if view == 1 else 0)
    return [center[0]+distance*math.cos(elevation)*math.cos(azimuth),
            center[1]+distance*math.cos(elevation)*math.sin(azimuth),
            center[2]+distance*math.sin(elevation)]


def frame_and_capture_scene(command_results, run_id, request=None):
    if not hasattr(unreal, "UnrealEditorSubsystem") or not hasattr(unreal, "EditorActorSubsystem"):
        return None
    scene_actions = {"level.create_primitive", "level.spawn_actor", "level.set_actor_transform"}
    labels = set()
    names = set()
    for item in command_results:
        if not item.get("success") or item.get("skipped") or item.get("action") not in scene_actions:
            continue
        data = item.get("data") or {}
        if data.get("actor_label") or data.get("label"):
            labels.add(data.get("actor_label") or data.get("label"))
        if data.get("actor_name") or data.get("name"):
            names.add(data.get("actor_name") or data.get("name"))
    paths = set((request or {}).get('actor_paths', []))
    if not labels and not names and not paths:
        return None
    try:
        actor_sub = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
        all_actors = actor_sub.get_all_level_actors()
        matched = [
            a for a in all_actors
            if a.get_path_name() in paths or a.get_name() in names or a.get_actor_label() in labels
        ]
        if not matched:
            return None
        matched_paths = {a.get_path_name() for a in matched}
        for a in all_actors:
            if a.get_path_name() in matched_paths or not hasattr(a, "get_attach_parent_actor"):
                continue
            parent = a.get_attach_parent_actor()
            if parent is not None and parent.get_path_name() in matched_paths:
                matched.append(a)
                matched_paths.add(a.get_path_name())
        mins = [float("inf"), float("inf"), float("inf")]
        maxs = [float("-inf"), float("-inf"), float("-inf")]
        for actor in matched:
            if hasattr(actor, "get_actor_bounds"):
                origin, extent = actor.get_actor_bounds(False)
                o = vector_values(origin)
                e = vector_values(extent)
            else:
                o = vector_values(actor.get_actor_location())
                e = [50.0, 50.0, 50.0]
            for i in range(3):
                mins[i] = min(mins[i], o[i] - max(e[i], 5.0))
                maxs[i] = max(maxs[i], o[i] + max(e[i], 5.0))
        center = [(mins[i] + maxs[i]) * 0.5 for i in range(3)]
        extent = [(maxs[i] - mins[i]) * 0.5 for i in range(3)]
        azim = math.radians(-142.0)
        for a in all_actors:
            if "DirectionalLight" in a.get_class().get_path_name() and hasattr(a, "get_actor_forward_vector"):
                fwd = vector_values(a.get_actor_forward_vector())
                if abs(fwd[0]) + abs(fwd[1]) > 1e-3:
                    azim = math.atan2(-fwd[1], -fwd[0]) + math.radians(28.0)
                break
        cam_xyz = capture_camera_position(center, extent, azim, (request or {}).get('view', 0))
        cam_loc = make_vector(cam_xyz, [200.0, 200.0, 150.0])
        center_vec = make_vector(center, [0.0, 0.0, 50.0])
        if hasattr(unreal, "MathLibrary") and hasattr(unreal.MathLibrary, "find_look_at_rotation"):
            cam_rot = unreal.MathLibrary.find_look_at_rotation(cam_loc, center_vec)
        else:
            cam_rot = make_rotator([-24.0, -142.0, 0.0])
        editor_sub = unreal.get_editor_subsystem(unreal.UnrealEditorSubsystem)
        if editor_sub is not None and hasattr(editor_sub, "set_level_viewport_camera_info"):
            editor_sub.set_level_viewport_camera_info(cam_loc, cam_rot)
        info = {
            'view': (request or {}).get('view', 0),
            'actor_paths': sorted(a.get_path_name() for a in matched),
            "framed_actors": len(matched),
            "camera_location": [round(x, 2) for x in cam_xyz],
            "camera_rotation": [round(x, 2) for x in rotator_values(cam_rot)],
            "bounds": {"origin": [round(x, 2) for x in center], "extent": [round(x, 2) for x in extent]},
        }
        world = editor_sub.get_editor_world() if editor_sub and hasattr(editor_sub, "get_editor_world") else None
        if world is not None and hasattr(unreal, "RenderingLibrary") and hasattr(unreal, "SceneCapture2D"):
            capture_actor = actor_sub.spawn_actor_from_class(unreal.SceneCapture2D, cam_loc, cam_rot)
            if capture_actor is not None:
                try:
                    comp = capture_actor.get_editor_property("capture_component2d")
                    fmt = getattr(getattr(unreal, "TextureRenderTargetFormat", None), "RTF_RGBA8_SRGB", None)
                    rt = (unreal.RenderingLibrary.create_render_target2d(world, 384, 384, fmt)
                          if fmt is not None else unreal.RenderingLibrary.create_render_target2d(world, 384, 384))
                    comp.set_editor_property("texture_target", rt)
                    comp.set_editor_property("capture_every_frame", False)
                    comp.set_editor_property("capture_on_movement", False)
                    if hasattr(unreal, "SceneCaptureSource"):
                        src = getattr(unreal.SceneCaptureSource, "SCS_FINAL_TONE_CURVE_HDR",
                                      getattr(unreal.SceneCaptureSource, "SCS_FINAL_COLOR_LDR", None))
                        if src is not None:
                            comp.set_editor_property("capture_source", src)
                    comp.capture_scene()
                    audit_dir = os.path.join(os.path.dirname(os.path.dirname(SCRIPT_DIR)), "Saved", "HarnessAudit")
                    os.makedirs(audit_dir, exist_ok=True)
                    fname = "viewport_" + str(run_id) + ".png"
                    unreal.RenderingLibrary.export_render_target(world, rt, audit_dir, fname)
                    png_path = os.path.join(audit_dir, fname)
                    if os.path.isfile(png_path):
                        info["image_path"] = png_path
                finally:
                    actor_sub.destroy_actor(capture_actor)
        return info
    except Exception:
        return None


def dirty_project_packages():
    saving = unreal.EditorLoadingAndSavingUtils
    return {package.get_name(): package
            for package in list(saving.get_dirty_content_packages()) + list(saving.get_dirty_map_packages())
            if package.get_name().startswith("/Game/")}


def auto_save_command_result(command_result, dirty_before, owned_packages):
    dirty_after = dirty_project_packages()
    changed = {path.split(':', 1)[0].split('.', 1)[0]
               for path in command_result.get('changed_objects', []) if path.startswith('/Game/')}
    owned = set(owned_packages)
    packages = sorted((dirty_after.keys() - dirty_before.keys()) |
                      (dirty_after.keys() & changed & owned))
    if packages:
        require(unreal.EditorLoadingAndSavingUtils.save_packages(
            [dirty_after[path] for path in packages], False
        ), "Could not auto-save changed packages: " + ", ".join(packages), "auto_save_failed")
        require(not set(packages).intersection(dirty_project_packages()),
                'Auto-save returned success but packages remain dirty: ' + ', '.join(packages),
                'auto_save_unconfirmed')
        command_result["auto_saved_packages"] = packages


def main():
    global RESULT_CONTEXT
    RESULT_CONTEXT = {}
    GRAPH_NODE_ALIASES.clear()
    result = {
        "format_version": "1.0",
        "harness_version": HARNESS_VERSION,
        "run_id": str(uuid.uuid4()),
        "started_at": datetime.now(timezone.utc).isoformat(),
        "success": True,
        "commands": [],
        "changed_objects": [],
        "recipes": [],
        "errors": [],
    }
    try:
        document = globals().get("CLAIMED_DOCUMENT")
        if document is None:
            document = load_json_file(ACTIONS_FILE)
        if isinstance(document, dict) and isinstance(document.get("run_id"), str):
            result["run_id"] = document["run_id"]
        require(set(ACTION_HANDLERS) == set(_CONTRACT["ACTION_SCHEMAS"]),
                "Installed executor and action contract are incompatible", "contract_mismatch")
        document, recipe_summaries = expand_document_recipes(document)
        result["recipes"] = recipe_summaries
        commands = validate_document(document)
        RESULT_CONTEXT['_viewport_request'] = document.get('viewport_capture')
        if len(commands) == 1 and commands[0]["action"] == "gameplay.verify_startup" and not document.get("dry_run"):
            verify_startup(commands[0], result)
            return
        if document.get("dry_run", False):
            result["dry_run"] = True
            validate_variable_preflight(commands)
            result["plan"] = [
                {
                    "id": command["id"],
                    "action": command["action"],
                    "mutating": command["action"] in MUTATING_ACTIONS,
                    "depends_on": command.get("depends_on", []),
                    "recipe_id": command.get("recipe_id"),
                    "arguments": command.get("arguments", {}),
                }
                for command in commands
            ]
            commands = []
        command_status = {}
        for command in commands:
            command_id = command.get("id", "<missing id>")
            failed_dependencies = [
                dependency
                for dependency in set(command.get("depends_on", [])) | {
                    ref.split(".", 1)[0] for ref in _CONTRACT["references"](command.get("arguments", {}))
                    if command.get("action") not in {"recipe.execute", "recipe.validate"}
                }
                if command_status.get(dependency) is not True
            ]
            blocked = not result["success"] and _CONTRACT["is_mutating"](command)
            if failed_dependencies or blocked:
                dependency_error = HarnessError(
                    "dependency_failed" if failed_dependencies else "execution_blocked",
                    "Failed dependencies: " + ", ".join(sorted(failed_dependencies)) if failed_dependencies
                    else "Mutation/save blocked after an earlier batch failure",
                )
                result["commands"].append(
                    {
                        "id": command_id,
                        "action": command.get("action"),
                        "recipe_id": command.get("recipe_id"),
                        "success": False,
                        "skipped": True,
                        "error": str(dependency_error),
                        "error_code": dependency_error.code,
                        "changed_objects": [],
                    }
                )
                command_status[command_id] = False
                result["success"] = False
                result["errors"].append(error_record(dependency_error, command_id))
                continue
            try:
                auto_save = (document.get("auto_save") and _CONTRACT["is_mutating"](command)
                             and command["action"] not in {"project.save", "asset.save", "level.open"}
                             and command.get("arguments", {}).get("save") is not False)
                if auto_save:
                    CURRENT_CHANGED_OBJECTS.clear()
                    dirty_before = dirty_project_packages()
                command_result = execute_command(command)
                if auto_save and not command_result.get("skipped"):
                    owned = set(document.get('auto_save_owned_packages', []))
                    owned.update(path for row in result['commands'] if row.get('success')
                                 for path in row.get('auto_saved_packages', []))
                    auto_save_command_result(command_result, dirty_before, owned)
                result["commands"].append(command_result)
                merge_changed(result["changed_objects"], command_result["changed_objects"])
                command_status[command_id] = bool(command_result.get("success")) and not command_result.get("skipped", False)
            except Exception as error:
                error_text = str(error)
                log_error(command_id + ": " + error_text)
                error_details = getattr(error, "details", {})
                result_command = {
                    "id": command_id,
                    "action": command.get("action"),
                    "recipe_id": command.get("recipe_id") or error_details.get("recipe_id"),
                    "success": False,
                    "error": error_text,
                    "error_code": getattr(error, "code", "execution_failed"),
                    "changed_objects": list(CURRENT_CHANGED_OBJECTS),
                }
                result["commands"].append(result_command)
                merge_changed(result["changed_objects"], CURRENT_CHANGED_OBJECTS)
                result["errors"].append(error_record(error, command_id, True))
                command_status[command_id] = False
                result["success"] = False
    except Exception as error:
        result["success"] = False
        result["errors"].append(error_record(error, None, True))
        log_error(str(error))

    write_result(result)


def write_result(result):
    if result["success"] and not result.get("dry_run"):
        capture = frame_and_capture_scene(result["commands"], result["run_id"],
                                          RESULT_CONTEXT.get('_viewport_request'))
        if capture is not None:
            result["viewport_capture"] = capture
    result["audit_path"] = RESULT_FILE
    result["partial_changes"] = not result["success"] and bool(result["changed_objects"])
    result["finished_at"] = datetime.now(timezone.utc).isoformat()
    save_json_file(RESULT_FILE, result)
    if result["success"]:
        log("All commands completed successfully")
    else:
        log_error("Some commands failed")
    log("Result file: " + RESULT_FILE)


main()

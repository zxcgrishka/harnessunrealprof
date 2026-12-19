"""Safe declarative backend registry for Unreal JSON adapters."""
import copy


class BackendError(RuntimeError):
    def __init__(self, code, message, details=None):
        super().__init__(message)
        self.code = code
        self.details = details or {}


class BackendRegistry:
    """Registry for the deliberately small, declarative adapter contract."""

    OPERATIONS = ("capabilities", "describe", "validate", "inspect", "mutate", "diagnostics")
    LIFECYCLE_OPERATIONS = ("validate", "inspect", "mutate", "diagnostics")

    def __init__(self):
        self._adapters = {}

    @staticmethod
    def _non_empty_string(value, field):
        if not isinstance(value, str) or not value.strip():
            raise BackendError("invalid_backend", field + " must be a non-empty string")
        return value

    @classmethod
    def _metadata(cls, adapter):
        for field in ("version", "engine"):
            cls._non_empty_string(adapter[field], field)
        capabilities = adapter["capabilities"]
        if not isinstance(capabilities, list) or any(
            not isinstance(item, str) or not item.strip() for item in capabilities
        ):
            raise BackendError("invalid_backend", "capabilities must be a list of non-empty strings")
        if len(set(capabilities)) != len(capabilities):
            raise BackendError("invalid_backend", "capabilities must not contain duplicates")
        lifecycle = adapter.get("lifecycle")
        if lifecycle is None:
            lifecycle = [name for name in cls.LIFECYCLE_OPERATIONS if name in adapter["operations"]]
        if not isinstance(lifecycle, list) or any(
            item not in cls.LIFECYCLE_OPERATIONS for item in lifecycle
        ) or len(set(lifecycle)) != len(lifecycle):
            raise BackendError("invalid_backend", "lifecycle must be a list of unique lifecycle operations")
        dependency = adapter.get("dependency")
        if dependency is not None and not isinstance(dependency, (str, dict)):
            raise BackendError("invalid_backend", "dependency must be a string or object")
        if isinstance(dependency, str) and not dependency.strip():
            raise BackendError("invalid_backend", "dependency must be a non-empty string")
        if isinstance(dependency, dict):
            name = dependency.get("name")
            if not isinstance(name, str) or not name.strip():
                raise BackendError("invalid_backend", "dependency.name must be a non-empty string")
            if "available" in dependency and not isinstance(dependency["available"], bool):
                raise BackendError("invalid_backend", "dependency.available must be a boolean")
        return lifecycle

    def register(self, adapter):
        if not isinstance(adapter, dict):
            raise BackendError("invalid_backend", "Backend adapter must be an object")
        backend_id = adapter.get("backend_id")
        if not isinstance(backend_id, str) or not backend_id.strip():
            raise BackendError("invalid_backend", "backend_id must be a non-empty string")
        if backend_id in self._adapters:
            raise BackendError("backend_conflict", "Backend is already registered: " + backend_id)
        required = {"backend_id", "version", "engine", "capabilities", "operations"}
        missing = sorted(required - set(adapter))
        if missing:
            raise BackendError("invalid_backend", "Missing backend fields: " + ", ".join(missing))
        if not isinstance(adapter["operations"], dict):
            raise BackendError("invalid_backend", "operations must be an object")
        schemas = adapter.get("operation_schemas", {})
        if (not isinstance(schemas, dict) or set(schemas) - set(adapter["operations"])
                or any(not isinstance(value, dict) or value.get("type") != "object" for value in schemas.values())):
            raise BackendError("invalid_backend", "operation_schemas must describe registered object payloads")
        lifecycle = self._metadata(adapter)
        for operation, handler in adapter["operations"].items():
            if operation not in self.OPERATIONS or not callable(handler):
                raise BackendError("invalid_backend", "Unsupported backend operation: " + str(operation))
        if any(operation not in adapter["operations"] for operation in lifecycle):
            raise BackendError("invalid_backend", "lifecycle references an unavailable operation")
        stored = copy.deepcopy(adapter)
        stored["lifecycle"] = list(lifecycle)
        stored["_explicit_lifecycle"] = "lifecycle" in adapter
        self._adapters[backend_id] = stored
        return self.describe(backend_id)

    def capabilities(self):
        return [self.describe(name) for name in sorted(self._adapters)]

    def describe(self, backend_id):
        adapter = self._adapters.get(backend_id)
        if adapter is None:
            raise BackendError("backend_not_found", "Unknown backend: " + str(backend_id))
        result = {
            "backend_id": backend_id,
            "version": adapter["version"],
            "engine": adapter["engine"],
            "capabilities": list(adapter["capabilities"]),
            "enabled": adapter.get("enabled", True) is True,
            "dependency": adapter.get("dependency"),
            "operations": {name: {"access": "write" if name == "mutate" else "read",
                                   "available": adapter.get("enabled", True) is True and not (isinstance(adapter.get("dependency"), dict) and adapter["dependency"].get("available") is False),
                                   "arguments_schema": copy.deepcopy(adapter.get("operation_schemas", {}).get(name, {"type": "object"})),
                                   "payload_contract": ("Declared operation schema; adapter enforces its fields." if name in adapter.get("operation_schemas", {}) else "Opaque adapter-specific fields; this object schema is only the registry envelope, not a full payload contract."),
                                   "limitations": "Adapter validates its declarative payload; no arbitrary code execution."}
                           for name in sorted(adapter["operations"])},
        }
        if adapter.get("_explicit_lifecycle"):
            result["lifecycle"] = list(adapter["lifecycle"])
        return result

    def invoke(self, backend_id, operation, payload):
        adapter = self._adapters.get(backend_id)
        if adapter is None:
            raise BackendError("backend_not_found", "Unknown backend: " + str(backend_id))
        if adapter.get("enabled", True) is not True:
            raise BackendError("backend_disabled", "Backend is disabled: " + backend_id)
        dependency = adapter.get("dependency")
        if isinstance(dependency, dict) and dependency.get("available") is False:
            raise BackendError("backend_dependency_missing", "Backend dependency is unavailable: " + dependency["name"], {"backend_id": backend_id, "dependency": dependency["name"]})
        handler = adapter["operations"].get(operation)
        if handler is None:
            raise BackendError("backend_dependency_missing", "Backend operation is unavailable: " + operation, {"backend_id": backend_id, "operation": operation})
        if not isinstance(payload, dict):
            raise BackendError("invalid_backend", "Backend payload must be an object", {"backend_id": backend_id, "operation": operation})
        try:
            return handler(payload)
        except BackendError:
            raise
        except Exception as error:
            raise BackendError("backend_operation_failed", str(error), {"backend_id": backend_id, "operation": operation})

    def validate(self, backend_id, payload):
        return self.invoke(backend_id, "validate", payload)

    def inspect(self, backend_id, payload):
        return self.invoke(backend_id, "inspect", payload)

    def mutate(self, backend_id, payload):
        return self.invoke(backend_id, "mutate", payload)

    def diagnostics(self, backend_id, payload):
        return self.invoke(backend_id, "diagnostics", payload)


def register_stock_backends(registry, unreal, actor_reader, changed=None):
    """Register compiled-in read tools. No file imports, scripts or user callbacks."""
    schema = {"type": "object", "additionalProperties": False, "required": ["tool"],
              "properties": {"tool": {"enum": ["actors.summary"]}, "query": {"type": "string", "maxLength": 256},
                             "limit": {"type": "integer", "minimum": 1, "maximum": 1000}}}

    def inspect(payload):
        if (set(payload) - {"tool", "query", "limit"} or payload.get("tool") != "actors.summary"
                or not isinstance(payload.get("query", ""), str) or len(payload.get("query", "")) > 256
                or type(payload.get("limit", 100)) is not int or not 1 <= payload.get("limit", 100) <= 1000):
            raise BackendError("invalid_backend_payload", "Expected actors.summary tool, optional query and integer limit 1..1000")
        if not hasattr(unreal, "EditorActorSubsystem"):
            raise BackendError("backend_dependency_missing", "EditorActorSubsystem is unavailable")
        subsystem = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
        actors = subsystem.get_all_level_actors()
        query = payload.get("query", "").casefold()
        matches = [actor for actor in actors if query in actor.get_actor_label().casefold()]
        classes = {}
        for actor in matches:
            path = actor.get_class().get_path_name()
            classes[path] = classes.get(path, 0) + 1
        selected = sorted(matches, key=lambda actor: actor.get_path_name())[:payload.get("limit", 100)]
        return {"tool": "actors.summary", "total": len(matches), "truncated": len(selected) < len(matches),
                "class_counts": classes, "actors": [actor_reader(actor) for actor in selected]}

    registry.register({"backend_id": "unreal.editor", "version": "1.0", "engine": "Unreal Editor",
        "capabilities": ["actors.summary"], "dependency": {"name": "EditorActorSubsystem",
        "available": hasattr(unreal, "EditorActorSubsystem")}, "lifecycle": ["inspect"],
        "operations": {"inspect": inspect}, "operation_schemas": {"inspect": schema}})

    register_authoring_backends(registry, unreal, changed or getattr(registry, "change_callback", None) or (lambda path: None))
    import os
    if os.environ.get("UNREAL_HARNESS_MCP_CONFIG"):
        from mcp_proxy import register_mcp_backends
        register_mcp_backends(registry)


def register_authoring_backends(registry, unreal, changed):
    """Narrow subsystem authoring. Never overwrite existing assets or run scripts."""
    import re

    package = {"type": "string", "pattern": "^/Game/[A-Za-z0-9_/]+$", "maxLength": 256}

    def path(value):
        if not isinstance(value, str) or not re.fullmatch(r"/Game/(?:[A-Za-z0-9_]+/)*[A-Za-z0-9_]+", value) or len(value) > 256:
            raise BackendError("invalid_backend_payload", "Expected canonical /Game package path")
        return value

    def asset(value, cls):
        loaded = unreal.load_asset(path(value))
        if loaded is None or not isinstance(loaded, cls):
            raise BackendError("invalid_backend_payload", "Asset has an unexpected type or does not exist")
        return loaded

    def empty(value):
        value = path(value)
        if unreal.EditorAssetLibrary.does_asset_exist(value):
            raise BackendError("asset_conflict", "Destination already exists: " + value)
        return value.rsplit("/", 1)

    def describe_asset(loaded):
        return {"path": loaded.get_path_name(), "class": loaded.get_class().get_path_name()}

    if all(hasattr(unreal, k) for k in ("LevelSequence", "LevelSequenceFactoryNew", "AssetToolsHelpers", "EditorAssetLibrary")):
        def inspect_sequence(payload):
            if set(payload) != {"tool", "package_path"} or payload.get("tool") != "sequence.inspect":
                raise BackendError("invalid_backend_payload", "Expected sequence.inspect and package_path")
            sequence = asset(payload['package_path'], unreal.LevelSequence)
            return dict(describe_asset(sequence), start_frame=sequence.get_playback_start(), end_frame=sequence.get_playback_end(),
                        bindings=[{"name": str(b.get_name()), "id": str(b.get_id()),
                                   "tracks": [t.get_class().get_path_name() for t in b.get_tracks()]} for b in sequence.get_bindings()])

        def create_sequence(payload):
            if set(payload) - {"tool", "package_path", "start_frame", "end_frame", "actor_paths"} or payload.get('tool') != 'sequence.create':
                raise BackendError("invalid_backend_payload", "Expected sequence.create payload")
            start, end = payload.get('start_frame', 0), payload.get('end_frame', 120)
            actors = payload.get('actor_paths', [])
            if type(start) is not int or type(end) is not int or not -1000000 <= start < end <= 1000000:
                raise BackendError("invalid_backend_payload", "Invalid integer playback range")
            if not isinstance(actors, list) or len(actors) > 100 or any(not isinstance(a, str) or len(a) > 1024 for a in actors) or len(set(actors)) != len(actors):
                raise BackendError("invalid_backend_payload", "Expected up to 100 unique actor paths")
            resolved = []
            if actors:
                subsystem = unreal.get_editor_subsystem(unreal.EditorActorSubsystem)
                by_path = {a.get_path_name(): a for a in subsystem.get_all_level_actors()}
                if any(a not in by_path for a in actors):
                    raise BackendError("invalid_backend_payload", "Actor path does not resolve in current level")
                resolved = [by_path[a] for a in actors]
            folder, name = empty(payload.get('package_path'))
            sequence = unreal.AssetToolsHelpers.get_asset_tools().create_asset(name, folder, unreal.LevelSequence, unreal.LevelSequenceFactoryNew())
            if sequence is None:
                raise BackendError("backend_operation_failed", "LevelSequence factory failed")
            changed(sequence.get_path_name())
            sequence.set_playback_start(start)
            sequence.set_playback_end(end)
            for actor in resolved:
                sequence.add_possessable(actor)
            return inspect_sequence({'tool': 'sequence.inspect', 'package_path': payload['package_path']})

        registry.register({"backend_id": "unreal.sequencer", "version": "1.0", "engine": "Unreal Editor",
            "capabilities": ["sequence.create", "sequence.inspect"], "lifecycle": ["inspect", "mutate"],
            "operations": {"inspect": inspect_sequence, "mutate": create_sequence},
            "operation_schemas": {"inspect": {"type": "object", "additionalProperties": False, "required": ["tool", "package_path"],
                "properties": {"tool": {"enum": ["sequence.inspect"]}, "package_path": package}},
                "mutate": {"type": "object", "additionalProperties": False, "required": ["tool", "package_path"],
                "properties": {"tool": {"enum": ["sequence.create"]}, "package_path": package,
                    "start_frame": {"type": "integer", "minimum": -1000000, "maximum": 1000000},
                    "end_frame": {"type": "integer", "minimum": -1000000, "maximum": 1000000},
                    "actor_paths": {"type": "array", "maxItems": 100, "uniqueItems": True, "items": {"type": "string", "maxLength": 1024}}}}}})

    def register_template(backend, class_name):
        if not all(hasattr(unreal, k) for k in (class_name, 'EditorAssetLibrary', 'AssetToolsHelpers')):
            return
        cls = getattr(unreal, class_name)

        def inspect_template(payload):
            if set(payload) != {'tool', 'package_path'} or payload.get('tool') != 'asset.inspect':
                raise BackendError('invalid_backend_payload', 'Expected asset.inspect and package_path')
            loaded = asset(payload['package_path'], cls)
            result = dict(describe_asset(loaded), workflow='subsystem_asset_inspect', limitations='Graph editing and runtime behavior require dedicated verification')
            if class_name == 'ControlRigBlueprint':
                result['native_member_variables'] = [str(v) for v in loaded.get_member_variables()]
            return result

        def create_blank(payload):
            if set(payload) - {'tool', 'package_path', 'float_variables'} or payload.get('tool') != 'asset.create':
                raise BackendError('invalid_backend_payload', 'Expected asset.create and package_path')
            variables = payload.get('float_variables', {})
            import math
            if not isinstance(variables, dict) or len(variables) > 16 or any(
                    not isinstance(k, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_]{0,63}', k)
                    or type(v) not in (int, float) or not math.isfinite(v) for k, v in variables.items()):
                raise BackendError('invalid_backend_payload', 'Expected up to 16 named finite float defaults')
            if variables and class_name != 'ControlRigBlueprint':
                raise BackendError('invalid_backend_payload', 'float_variables are supported only for Control Rig')
            factory_name = {'NiagaraSystem': 'NiagaraSystemFactoryNew', 'WidgetBlueprint': 'WidgetBlueprintFactory',
                            'ControlRigBlueprint': 'ControlRigBlueprintFactory'}[class_name]
            if not hasattr(unreal, factory_name):
                raise BackendError('backend_dependency_missing', 'Native factory is unavailable')
            folder, name = empty(payload.get('package_path'))
            factory = getattr(unreal, factory_name)()
            if class_name == 'WidgetBlueprint':
                factory.set_editor_property('parent_class', unreal.UserWidget)
            result = unreal.AssetToolsHelpers.get_asset_tools().create_asset(name, folder, cls, factory)
            if result is None:
                raise BackendError('backend_operation_failed', 'Native factory creation failed')
            changed(result.get_path_name())
            if class_name == 'ControlRigBlueprint':
                for variable, default in variables.items():
                    created = result.add_member_variable(variable, 'float', True, False, str(float(default)))
                    if str(created) != variable:
                        raise BackendError('backend_operation_failed', 'Control Rig variable creation failed')
                result.recompile_vm()
            return dict(inspect_template({'tool': 'asset.inspect', 'package_path': payload['package_path']}),
                        workflow='native_factory_create', float_variables=variables)

        def duplicate_template(payload):
            if payload.get('tool') == 'asset.create':
                return create_blank(payload)
            if set(payload) != {'tool', 'package_path', 'template_path'} or payload.get('tool') != 'asset.from_template':
                raise BackendError('invalid_backend_payload', 'Expected asset.from_template, package_path and template_path')
            template = asset(payload['template_path'], cls)
            folder, name = empty(payload['package_path'])
            result = unreal.AssetToolsHelpers.get_asset_tools().duplicate_asset(name, folder, template)
            if result is None:
                raise BackendError('backend_operation_failed', 'Template duplication failed')
            changed(result.get_path_name())
            return inspect_template({'tool': 'asset.inspect', 'package_path': payload['package_path']})

        registry.register({'backend_id': backend, 'version': '1.0', 'engine': 'Unreal Editor',
            'capabilities': ['asset.create', 'asset.from_template', 'asset.inspect'], 'lifecycle': ['inspect', 'mutate'],
            'operations': {'inspect': inspect_template, 'mutate': duplicate_template},
            'operation_schemas': {'inspect': {'type': 'object', 'additionalProperties': False, 'required': ['tool', 'package_path'],
                'properties': {'tool': {'enum': ['asset.inspect']}, 'package_path': package}},
                'mutate': {'type': 'object', 'additionalProperties': False, 'required': ['tool', 'package_path'],
                'properties': {'tool': {'enum': ['asset.create', 'asset.from_template']}, 'package_path': package, 'template_path': package,
                    'float_variables': {'type': 'object', 'maxProperties': 16, 'additionalProperties': {'type': 'number'}}}}}})

    for backend, cls in [('unreal.niagara', 'NiagaraSystem'), ('unreal.umg', 'WidgetBlueprint'), ('unreal.control_rig', 'ControlRigBlueprint')]:
        register_template(backend, cls)

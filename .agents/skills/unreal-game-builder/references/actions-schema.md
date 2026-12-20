# Unreal Harness Command Reference (UE 5.8)

`Content/Python/execute_actions.py` and its `ACTION_HANDLERS` mapping are authoritative. Use `system.describe_actions` for runtime discovery. Public fields use `snake_case`; Unreal virtual paths begin with `/Game` unless an engine asset is explicitly accepted.

## Document contract

```json
{
  "format_version": "1.0",
  "dry_run": false,
  "commands": [
    {"id": "unique_id", "action": "system.capabilities", "depends_on": [], "arguments": {}}
  ]
}
```

The executor validates the complete document before making changes. IDs must be unique, dependencies must reference earlier commands, and the limit is 200 commands. With `dry_run: true`, the result contains a validated plan and performs no commands.

## Declarative recipes

Recipes support `parameter_schema` with `required` and primitive `types` (`string`, `number`, `boolean`, `array`, `object`). `recipe.validate` expands and validates a recipe without mutation; `recipe.execute` runs its expanded commands through the normal transaction and audit envelope. Command arguments may contain `{"$ref":"command_id.data.field"}` references to earlier command results. A command may declare `condition` with `ref` and one of `equals`, `not_equals`, or `exists`; false conditions produce a successful skipped command with no changed objects. References and conditions cannot execute code.


Top-level `recipes` expand into ordinary commands before dependency validation or mutation. A recipe has a unique `id`, one conflict mode, and a `commands` template. Exact `${name}` substitutions preserve the JSON value type; substitutions embedded in a larger string produce a string.

```json
{
  "format_version": "1.0",
  "dry_run": true,
  "commands": [],
  "recipes": [{
    "id": "layout",
    "conflict_mode": "reuse",
  "commands": [
      {"$repeat": {
        "items": [{"name":"A","x":0}, {"name":"B","x":200}],
        "template": {"id":"spawn_${name}","action":"level.spawn_actor","arguments":{"level":"current","class":"/Game/AI/BP_Block.BP_Block_C","actor_label":"Block ${name}","transform":{"location":["${x}",0,100]}}}
      }}
    ]
  }]
}
```

- `fail`: stop if the destination already exists.
- `reuse`: use the existing compatible object without replacing it.
- `update`: reuse the object and apply supported properties/operations. For `material.create`, this rebuilds the simple material expressions; for Blueprint components and level actors it updates later fields/transforms without creating duplicates.

`dry_run` returns the fully expanded command arguments. Recipes are bounded by the same 200-command limit. They do not add scripting, conditions, or arbitrary evaluation.

Every result uses a stable audit envelope:

```json
{
  "format_version": "1.0",
  "harness_version": "0.1.0",
  "run_id": "uuid",
  "success": true,
  "commands": [
    {
      "id": "unique_id",
      "action": "content.create_folder",
      "success": true,
      "data": {},
      "changed_objects": ["/Game/AI"]
    }
  ],
  "errors": [],
  "changed_objects": ["/Game/AI"]
}
```

Failed commands preserve the readable `error` field and add a stable `error_code`. Entries in the top-level `errors` array contain `command_id`, `code`, `message`, and a traceback for diagnostics. `changed_objects` is present on every executed command and at the top level; inspect it before retrying a failed mutating batch.

## Typed values

Transport values may use explicit typed envelopes; the executor never guesses an Unreal object, class, soft reference, or enum from a plain string:

```json
{"$type":"object","path":"/Game/AI/M_Iron.M_Iron"}
{"$type":"class","path":"/Script/Engine.Actor"}
{"$type":"soft_object","path":"/Game/AI/M_Iron.M_Iron"}
{"$type":"soft_class","path":"/Script/Engine.Actor"}
{"$type":"enum","name":"Visible"}
```

Typed envelopes accept only their documented fields. Object existence, class compatibility, property reflection, and enum-member validity remain Unreal-side responsibilities; transport-side codec validation only checks envelope shape.

## `object.describe`

Returns discovered editor properties on objects, class defaults or script structs. Use query, offset and limit to narrow the results. A partial list does not prove absence.

```json
{"id":"describe_object","action":"object.describe","arguments":{"object":"/Game/AI/M_Iron.M_Iron","limit":200}}
```

## `object.inspect`

Reads explicitly selected editor properties with a bounded recursive depth. Script struct paths return defaults. Inspect the owning asset for actual values. `properties` is required and no implicit bulk dump is performed.

```json
{"id":"inspect_object","action":"object.inspect","arguments":{"object":"/Game/AI/M_Iron.M_Iron","properties":["NaniteSettings"],"depth":2}}
```

## `object.set`

Sets explicitly selected editor properties inside the normal harness transaction. The target is reported in `changed_objects`; Unreal remains authoritative for reflected type compatibility and property metadata.

```json
{"id":"set_object","action":"object.set","arguments":{"object":"/Game/AI/M_Iron.M_Iron","properties":{"TwoSided":true}}}
```


Reflection failures use stable codes: `object_not_found` when the UObject cannot be loaded, `reflection_unavailable` when editor property metadata is unavailable, `property_not_found` for an unknown selected property, `property_read_failed` for a failed read, and `property_write_failed` for a failed write. `object.set` validates every property before calling `modify()` or changing any value.
`object.set` accepts the same explicit typed envelopes as the transport codec. `$type: object` and `$type: class` resolve loaded references before mutation; `$type: soft_object` and `$type: soft_class` preserve soft paths; `$type: enum` passes the explicit member name to Unreal. Nested arrays and maps are decoded recursively. Unknown envelope fields and unresolved hard references fail before `modify()`.
When Unreal exposes property metadata, `object.set` rejects `ReadOnly`, `EditConst`, `Transient`, and `Deprecated` flags before opening a mutation. Fake/runtime metadata may declare `type` as `bool`, `number`, `string`, `array`, `set`, `map`, or `enum`; mismatches return `property_type_mismatch`. Unreal remains authoritative for native `FProperty` compatibility when metadata is unavailable.
Metadata may additionally declare enum `values`, reference `class`, or struct `fields` and `required` lists. Invalid enum members return `enum_value_invalid`; incompatible references return `reference_type_mismatch`; unknown or missing struct fields return `struct_field_invalid`. These checks are pre-mutation checks.

## `object.describe_functions`

Returns the explicitly allowlisted callable functions for a loaded object class. This is a policy catalog, not a complete Unreal `UFunction` reflection dump. Unknown classes and functions are denied.

```json
{"id":"functions","action":"object.describe_functions","arguments":{"object":"/Game/Input/IMC_Default.IMC_Default"}}
```

## `object.call`

Invokes one explicitly allowlisted reflected function after validating the target, argument names, typed references, and policy. Calls run inside the normal editor transaction. A denied or invalid call is rejected before `modify()` and reports no changed objects.

```json
{"id":"map_key","action":"object.call","arguments":{"object":"/Game/Input/IMC_Default.IMC_Default","function":"MapKey","arguments":{"action":{"$type":"object","path":"/Game/Input/IA_Jump.IA_Jump"},"to_key":{"$type":"struct","class":"Key","value":{"key_name":"SpaceBar"}}}}}
```

The initial allowlist contains `UInputMappingContext::MapKey(const UInputAction*, FKey)`. Its catalog declares the reflected return fields `action` (typed UObject), `key` (struct `Key`), `triggers` (array), and `modifiers` (array). Return values are serialized through the reflected Python wrapper; mutating calls are transaction-scoped. In the validated UE 5.8.3 wrapper, `MapKey` returns these fields as bounded structured JSON. Generic enum, array, and out-parameter policy entries require separate native fixtures and are not implied by this function.




## `system.capabilities`

Returns harness and engine versions, supported actions, graph-bridge availability, and graph node kinds. `contract_fingerprint` identifies the argument schemas, result schemas, and mutation flags.

```json
{"id":"capabilities","action":"system.capabilities","arguments":{}}
```

## `system.describe_actions`

Returns the action catalog, its `contract_fingerprint`, and whether each action mutates editor state. The CLI requests this catalog when the fingerprint is missing or differs from its local copy.

```json
{"id":"describe","action":"system.describe_actions","arguments":{}}
```

## `recipe.validate`

Expands and validates a recipe without executing its commands.

```json
{"id":"check_recipe","action":"recipe.validate","arguments":{"recipe":{"id":"layout","commands":[]}}}
```

## `recipe.execute`

Expands and executes a validated recipe through the normal transaction and audit envelope. The result includes nested command results.

```json
{"id":"run_recipe","action":"recipe.execute","arguments":{"recipe":{"id":"layout","commands":[]}}}
```

## `backend.capabilities`

Lists registered backends and their supported operations.

```json
{"id":"backends","action":"backend.capabilities","arguments":{}}
```

## `backend.describe`

Returns the descriptor for one registered backend.

```json
{"id":"backend","action":"backend.describe","arguments":{"backend":"backend_id"}}
```

## `backend.operation`

Invokes a registered backend operation. `operation` must be one of `validate`, `inspect`, `mutate`, or `diagnostics`; `payload` is an object and defaults to `{}`. Discover registered backends with `backend.capabilities` first.

```json
{"id":"inspect_backend","action":"backend.operation","arguments":{"backend":"backend_id","operation":"inspect","payload":{}}}
```

## `content.create_folder`

```json
{"id":"folder","action":"content.create_folder","arguments":{"path":"/Game/AI"}}
```

## `content.list`

Lists asset paths with bounded output. Arguments: `path` (default `/Game`), `recursive`, `query`, and `limit` (1–2000).

```json
{"id":"list","action":"content.list","arguments":{"path":"/Game/AI","recursive":true,"query":"BP_","limit":200}}
```

## `asset.inspect`

```json
{"id":"asset","action":"asset.inspect","arguments":{"asset":"/Game/AI/BP_Test.BP_Test"}}
```

## `asset.search`

Lists registered assets under a virtual path without loading them. Supports `path`, `recursive`, optional `query`, optional asset `class`, and bounded `limit` (1–2000) plus `offset` (0–1000000). The response includes the full matching `total`, returned page `assets`, `has_more`, `truncated`, `offset`, and `limit`.

Use `blueprint_parent` with a known class object path such as `/Script/Engine.Pawn` to find Blueprint assets whose generated class derives from that class, including indirect descendants. The optional `class` filter still applies to the asset type. Inspect returned candidates before relying on their behavior.

Search and identity inspection accept both `/Game` and read-only `/Engine` roots.
Creation and saving still require `/Game`. `asset.inspect.exists_on_disk` is
`null` for Engine content because project package-file checks do not cover it.

```json
{"id":"search_page","action":"asset.search","arguments":{"path":"/Game/AI","recursive":true,"limit":100,"offset":100}}
```

## `asset.describe_types`

Returns asset classes and editor factory wrappers discoverable through AssetRegistry and the exposed AssetTools/Python API. It does not mutate project state. Results are bounded with `limit` (1–2000) and `offset` (0–1000000); classes and factories each include independent totals, offsets, and `has_more` metadata.

```json
{"id":"types","action":"asset.describe_types","arguments":{"limit":100,"offset":0}}
```

## `asset.create`

Creates an asset through Unreal Asset Tools. `folder` and `name` are required, along with a native `class` (or `asset_class`) or `factory` path. Existing assets can only be reused when compatible; replacement is disabled. Save the new asset explicitly with `asset.save` or `project.save`.

```json
{"id":"create_asset","action":"asset.create","arguments":{"folder":"/Game/AI","name":"Curve_Test","class":"/Script/Engine.CurveFloat"}}
```

## `asset.duplicate`

Duplicates one existing asset to a new package path. The destination must not already exist; replacement and deletion are not supported.

```json
{"id":"copy","action":"asset.duplicate","arguments":{"source":"/Game/AI/M_Source.M_Source","destination":"/Game/AI/M_Copy.M_Copy"}}
```

## `asset.save`

Saves only explicitly listed loaded assets or packages. At least one of `assets` or `packages` is required.

```json
{"id":"save_asset","action":"asset.save","arguments":{"assets":["/Game/AI/M_Copy.M_Copy"]}}
```

## `material.create`

Creates a simple Material with Base Color, Metallic, and Roughness expressions. Set `emissive_color` to connect a linear RGBA vector to Emissive Color. RGB channels can exceed 1 for HDR emission. Existing assets are never replaced.

```json
{"id":"iron","action":"material.create","arguments":{"folder":"/Game/AI/Materials","name":"M_Iron","base_color":[0.16,0.18,0.21,1.0],"metallic":1.0,"roughness":0.3}}
```

## `material.inspect`

Returns class, parent, expression count, and discoverable scalar/vector/static-switch parameters. For base materials, `emissive_connected` reports the input connection when the Unreal Python API exposes it. Check the `EmissiveColor` vector separately to verify its value.

```json
{"id":"inspect_material","action":"material.inspect","arguments":{"material":"/Game/AI/Materials/M_Iron.M_Iron"}}
```

## `material_instance.create`

```json
{"id":"instance","action":"material_instance.create","arguments":{"folder":"/Game/AI/Materials","name":"MI_IronDark","parent":"/Game/AI/Materials/M_Iron.M_Iron"}}
```

## `material_instance.set_parameters`

Parameter maps are optional. Parameter names must exist in the parent material. Set save=false to leave the changes unsaved.

```json
{"id":"params","action":"material_instance.set_parameters","arguments":{"material_instance":"/Game/AI/Materials/MI_IronDark.MI_IronDark","scalar":{"Roughness":0.4},"vector":{"Tint":[0.1,0.12,0.15,1.0]},"static_switch":{"UseDetail":true}}}
```

## `blueprint.widget.create`

Create a Widget Blueprint under /Game with folder, name and optional save. Use conflict_mode=reuse only for the existing Widget Blueprint at this path.

## `blueprint.widget.edit`

Pass blueprint, operations and optional save (default true). Operations add, set, reparent and remove work on a staged tree. Add the root without parent, then children by name. Use native class paths, e.g. /Script/UMG.VerticalBox, /Script/UMG.TextBlock. Use properties for the widget, slot for its panel slot, is_variable for graph access. Remove detaches the subtree.

## `blueprint.widget.inspect`

Pass blueprint. Verify root, compile_status and widgets containing name, class, parent, children, properties, slot and is_variable. Use gameplay.verify_startup assert_widget to verify an instance in Play.

## `blueprint.state.configure`

Pass blueprint, component_name, initial_state and transitions [{source,signal,target}]. Optional initial_flags and rule fields required_flags, blocked_flags, set_flags, clear_flags, delay (seconds). Unique source/signal pairs, one positive timer per source. Replacing rules requires conflict_mode=update. Compile and save by default. Call SendSignal on the component in Play.

## `blueprint.state.inspect`

Read blueprint and component_name. Inspect the declared initial_state, initial_flags, transitions, terminal_states and compile_status. Verify actual transitions through Play using assert_state, wait_state or invoke_event with observable effects.


## `blueprint.create`

Existing Blueprints are never replaced, even if `replace_existing` is supplied.

```json
{"id":"create_bp","action":"blueprint.create","arguments":{"folder":"/Game/AI/Blueprints","name":"BP_Test","parent_class":"/Script/Engine.Actor"}}
```

## `blueprint.inspect`

Returns parent/generated classes, current `compile_status`, graph names, components, transforms, meshes, and material slots.

```json
{"id":"inspect_bp","action":"blueprint.inspect","arguments":{"blueprint":"/Game/AI/Blueprints/BP_Test.BP_Test"}}
```

## `blueprint.compile`

Compilation success follows Unreal's `BlueprintStatus`, not merely completion of the editor call. Successful data includes `compile_status`; `BS_ERROR` returns the stable error code `blueprint_compile_failed` and does not report a successful command.

```json
{"id":"compile","action":"blueprint.compile","arguments":{"blueprint":"/Game/AI/Blueprints/BP_Test.BP_Test","save":false}}
```

## `blueprint.edit`

Operations: `add_component`, `add_variable`, `set_component_property`, `set_component_material`, `set_component_transform`, and `set_class_property`.

```json
{
  "id":"edit_bp","action":"blueprint.edit","arguments":{
    "blueprint":"/Game/AI/Blueprints/BP_Test.BP_Test",
    "operations":[
      {"operation":"add_component","component_type":"/Script/Engine.StaticMeshComponent","component_name":"Body","attach_to":"DefaultSceneRoot"},
      {"operation":"set_component_property","component_name":"Body","property":"static_mesh","value":"/Engine/BasicShapes/Sphere.Sphere"},
      {"operation":"set_component_material","component_name":"Body","slot":0,"material":"/Game/AI/Materials/M_Iron.M_Iron"},
      {"operation":"set_component_transform","component_name":"Body","location":[0,0,50],"rotation":[0,0,0],"scale":[1,1,1]}
    ],"compile":true,"save":false
  }
}
```

## `graph.describe`

Returns read-only context for an existing Blueprint graph: canonical graph name, node count, parent class, and generated class.

```json
{"id":"graph_context","action":"graph.describe","arguments":{"blueprint":"/Game/AI/Blueprints/BP_Test.BP_Test","graph":"EventGraph"}}
```

## `graph.search_functions`

Searches loaded UFunctions by one or more space-separated name terms before a Blueprint exists. Optional `owner_class` restricts the declaring class. Matches include exact function names, owner paths and optional Python signatures. Use `offset` and `limit` (1–100) for paging. Verify actual Blueprint pins and compilation separately.

```json
{"id":"functions","action":"graph.search_functions","arguments":{"query":"SetVisibility","limit":10}}
```

## `graph.search_nodes`

Searches the native graph bridge catalog for supported node kinds in the selected Blueprint graph. Results are candidates only; `ambiguous: true` means the caller must choose a returned `kind` and no node is selected automatically.

```json
{"id":"node_search","action":"graph.search_nodes","arguments":{"blueprint":"/Game/AI/Blueprints/BP_Test.BP_Test","graph":"EventGraph","query":"branch"}}
```

## `graph.describe_node`

Returns the stable `node_spec` for one supported node kind. The spec uses machine identifiers (`kind`, parameter names), not localized display text.

```json
{"id":"node_spec","action":"graph.describe_node","arguments":{"kind":"function_call"}}
```

Catalog failures use `blueprint_not_found`, `graph_not_found`, and `node_kind_not_found`.

## `blueprint.graph.inspect`

Returns node GUIDs, classes, titles, positions, pins, defaults, types, and links. The flat pins list also identifies the owner by node_guid, node_title and node_class.
`connections` lists output-to-input edges with endpoint GUID, class, title and pin.

```json
{"id":"graph","action":"blueprint.graph.inspect","arguments":{"blueprint":"/Game/AI/Blueprints/BP_Test.BP_Test","graph":"EventGraph"}}
```

## `blueprint.graph.add_node`

Supported `node.kind` values are reported by `system.capabilities`: `function_call`, `event`, `operator`, `custom_event`, `branch`, `sequence`, `reroute`, `self`, `variable_get`, `variable_set`, `dynamic_cast`, `struct_make`, and `struct_break`. `node_id` is a document-local alias usable by later graph commands.

```json
{"id":"add_int","action":"blueprint.graph.add_node","arguments":{"blueprint":"/Game/AI/Blueprints/BP_Test.BP_Test","graph":"EventGraph","node_id":"add_int","node":{"kind":"operator","owner_class":"/Script/Engine.KismetMathLibrary","function":"Add_IntInt"},"position":[300,0]}}
```

Kind-specific fields:
- `function_call` and `event`: `owner_class`, `function`.
- `operator`: `owner_class` and `function`; the current safe subset accepts only `/Script/Engine.KismetMathLibrary.Add_IntInt` and creates the native integer commutative operator node.
- `custom_event`: `event_name`; it must be a valid, non-duplicate custom event name and the graph must be an Event Graph.
- `variable_get` and `variable_set`: `variable_name` (the variable must already exist).
- `dynamic_cast`: `target_class`.
- `struct_make` and `struct_break`: `struct_path`, a fully-qualified native `UScriptStruct` object path such as `/Script/CoreUObject.Vector` or `/Script/CoreUObject.Transform`.

`blueprint.edit` `add_variable` accepts `name` and one of the safe basic `variable_type` values: `bool`, `byte`, `int`, `int64`, `float`, `double`, `string`, `name`, or `text`. Variables must not already exist.

`node_id` is a document-local alias usable by later graph commands.
 

## `blueprint.graph.add_event_input`

Add one input to an existing Custom Event identified by its inspected GUID. Supported parameter types are float, bool, int, string, vector, rotator and name. The event exposes the parameter as an output pin. Compile the owner and inspect its callers before setting values.

```json
{"id":"parameter","action":"blueprint.graph.add_event_input","arguments":{"blueprint":"/Game/AI/Blueprints/BP_Test.BP_Test","node":"event","parameter_name":"Amount","parameter_type":"float"}}
```

## `blueprint.graph.refresh_node`

Reconstruct a function call in its own Blueprint after the target signature changes. Inspect the pins again, connect values or set defaults and verify compilation and persistence of each edited Blueprint.

```json
{"id":"refresh","action":"blueprint.graph.refresh_node","arguments":{"blueprint":"/Game/AI/Blueprints/BP_Child.BP_Child","node":"call"}}
```

## `blueprint.graph.connect`

Unreal's K2 schema validates compatibility. Automatic conversion is allowed only between two unused pins. Link replacement requires a separate explicit disconnect. Pin matching ignores case, spaces, and underscores.

```json
{"id":"wire","action":"blueprint.graph.connect","arguments":{"blueprint":"/Game/AI/Blueprints/BP_Test.BP_Test","graph":"EventGraph","from":{"node":"begin_play","pin":"then"},"to":{"node":"branch","pin":"execute"}}}
```

## `blueprint.graph.set_pin_value`

Values are passed as strings to Unreal's graph schema.

```json
{"id":"condition","action":"blueprint.graph.set_pin_value","arguments":{"blueprint":"/Game/AI/Blueprints/BP_Test.BP_Test","graph":"EventGraph","node":"branch","pin":"condition","value":"true"}}
```


## `blueprint.graph.remove_node`

Removes a node identified by document-local `node` alias or node GUID. The graph defaults to `EventGraph`.

```json
{"id":"remove","action":"blueprint.graph.remove_node","arguments":{"blueprint":"/Game/AI/Blueprints/BP_Test.BP_Test","graph":"EventGraph","node":"branch"}}
```

## `blueprint.graph.disconnect`

Disconnects one link using `from` and `to` endpoint objects, or every link on a specified `node`/`pin` when `all` is true.

```json
{"id":"unwire","action":"blueprint.graph.disconnect","arguments":{"blueprint":"/Game/AI/Blueprints/BP_Test.BP_Test","from":{"node":"begin_play","pin":"then"},"to":{"node":"branch","pin":"execute"}}}
```

```json
{"id":"unwire_pin","action":"blueprint.graph.disconnect","arguments":{"blueprint":"/Game/AI/Blueprints/BP_Test.BP_Test","node":"branch","pin":"execute","all":true}}
```
## `level.raycast`

Trace a line in the current editor world on TraceTypeQuery1 (normally Visibility).
Use world coordinates in centimeters. The optional `trace_complex` defaults to false.

```json
{"id":"ground","action":"level.raycast","arguments":{"start":[-4000,0,20000],"end":[-4000,0,-20000]}}
```

A miss returns `hit: false`. A blocking hit includes `location`, `normal`,
`distance` and, when available, `actor_label` and `actor_path`. Check the
actor before interpreting a surface as terrain. Sample the center and perimeter
and inspect surrounding actors before placement. Rays only detect loaded blocking geometry.

## `level.open`

Submit alone with all packages clean. Open an existing project map with just
`level`. To create a new project map, supply a discovered World as `template`.
The destination must be unused. Verify `gameplay.inspect_level.world` and
inspect the new scene before editing. Never use an engine map as the destination.

```json
{"id":"open","action":"level.open","arguments":{"level":"/Game/Maps/Race","template":"/Engine/Maps/Templates/Template_Default"}}
```

## `level.inspect`

Static mesh actors optionally report `collision` with native `actor_enabled`, `enabled`, `pawn_response`, `simple_collision_count` and `trace_flag`. Enum values use Unreal member names such as `QUERY_AND_PHYSICS`, `BLOCK` and `CTF_USE_DEFAULT`. Unsupported queries omit their fields. Missing fields are unknown. A positive simple collision count confirms asset geometry, while actor enablement, component mode and channel response describe separate settings. These settings alone do not prove a successful vehicle drive in Play.

Arguments: `query`, exact `class`, `selected_only`, and `limit` (1–5000).
For an exact match use `actor_path` or `actor_label`.
The `tag` filter matches actors with that Unreal tag, and actor records include their tags.
Actor records include native world bounds (`origin`, `extent`) when available,
and `static_mesh` for mesh actors. World origin is not necessarily the geometric
center of the relevant map geometry. Static mesh actors expose `material` (slot 0)
and `materials` (object paths in slot order, null for empty slots).

```json
{"id":"level","action":"level.inspect","arguments":{"query":"Enemy","limit":200}}
```

## `level.create_primitive`

Places standard editor geometry directly, using validated built-in sources:
`shape` is `cube`, `sphere`, `cylinder`, `cone`, or `plane`. `actor_label` is
required; optional `transform` supplies location (centimeters), rotation
(degrees) and scale. No asset search or factory discovery is necessary.
The source must exist in the running engine; a missing source fails before
creation. Labels default to conflict mode `fail`; explicit `reuse`/`update`
require a compatible source mesh. Does not save the level automatically.
Use `material` to assign an existing material or material instance to slot 0.
Omit `color`, `metallic` and `roughness` when supplying a material path.
Verify `label` and `material` together in the same actor record using the full object path.

```json
{"id":"block","action":"level.create_primitive","arguments":{"shape":"cube","actor_label":"ExampleBlock","transform":{"location":[0,0,100],"scale":[2,1,1]}}}
```

Read back the exact returned actor identity with `level.inspect`, including
`primitive`, `static_mesh` and transform. In acceptance predicates bind the
identity and requested properties in the same matching actor record.

## `level.spawn_actor`

Blueprint generated-class paths end in `_C`. Loading a non-current level is intentional and should be explicit.

Provide exactly one of `class` or `asset`. `asset` places an existing placeable
asset using Unreal's actor factory; it does not create a Content Browser package.
Discover the source with `asset.search` and inspect it first. Engine content may
be referenced without writing to its package. Conflict reuse of an asset-backed
actor requires a verifiable matching source mesh; unknown bindings are rejected.

Supply `tags` to give a spawned actor stable selectors for level inspection and Play assertions. An explicit `update` replaces the tags when the field is present. With `reuse`, requested tags must match the existing tags.

```json
{"id":"place","action":"level.spawn_actor","arguments":{"asset":"/Game/Props/SM_Discovered.SM_Discovered","actor_label":"Placed Object","transform":{"location":[0,0,100]}}}
```

```json
{"id":"spawn","action":"level.spawn_actor","arguments":{"level":"current","class":"/Game/AI/Blueprints/BP_Test.BP_Test_C","actor_label":"Test Actor","transform":{"location":[0,0,100],"rotation":[0,0,0],"scale":[1,1,1]}}}
```

## `level.set_actor_transform`

Identify exactly one actor by `actor_name` or `actor_label`. Bind edits to the inspected `actor_path` and `expected_world` to reject map switches. Omitted transform fields retain their current values.

```json
{"id":"move","action":"level.set_actor_transform","arguments":{"actor_label":"Test Actor","transform":{"location":[100,200,100]}}}
```

## `level.delete_actor`

Deletes one loaded actor at the exact inspected `actor_path`. This standalone
command requires `confirmed: true` and cannot be used by model plans or recipes.
Use `/delete <exact Outliner label>` or `delete-actor` for inspection, operator
confirmation, and an independent absence check. The level is not saved.

```json
{"id":"remove","action":"level.delete_actor","arguments":{"actor_path":"/Game/Map.Map:PersistentLevel.Actor_0","confirmed":true}}
```

## `level.set_actor_property`

Sets one reflected editor property on exactly one actor.

```json
{"id":"tag","action":"level.set_actor_property","arguments":{"actor_label":"Test Actor","property":"tags","value":["Codex"]}}
```

## `project.inspect_state`

Read current world, dirty packages and dependencies. Optional package_paths accepts up to 200 project packages. Require complete=true before writing.

## `project.save`

Saves the current level by default. Asset saves default to false. With save_assets=true, supply explicit asset_paths. Unrelated dirty packages are never globally saved.

Mutating commands participate in editor Undo transactions. Persistence is explicit through this action unless a command's own `save` option is enabled.

```json
{"id":"save","action":"project.save","depends_on":["spawn"],"arguments":{"save_level":true,"save_assets":false}}
```

## `gameplay.inspect_level`

Reads the current editor world, its GameMode override, and the override's configured default Pawn class. A null override means the level inherits project settings.

## `gameplay.set_mode`

Takes the inspected `world` and `expected_mode` plus the desired `game_mode` class path. Supply null to clear the override. It checks that the world and previous override still match, accepts only GameModeBase subclasses, and leaves saving to `project.save` with `save_assets: false`.

To configure a new GameMode Blueprint's `default_pawn_class`, use `blueprint.edit` with `set_class_property` and a typed class reference such as `{"$type":"class","path":"/Game/BP_Player.BP_Player_C"}`.

## `gameplay.inspect_play`

Reads the GameMode, local controller and possessed Pawn classes from an active Play world. The configured default Pawn and the actual possessed Pawn are separate observations.

## `gameplay.verify_startup`

Submit as a standalone command with the current editor world object path, expected GameMode class and expected possessed Pawn class. It requests Play, checks what Unreal actually starts, and waits for the test session to end before reporting success. Use a single-player editor Play configuration. An existing Play session is left alone.

Optional `steps` runs up to eight ordered checks after startup. `move_pawn` teleports the possessed Pawn to a world position. `assert_overlap` checks whether it overlaps the single runtime actor with the given tag. `assert_property` reads a scalar property of `"game_mode"`, `"pawn"`, or an actor selected by `{"tag":"..."}`. An assertion waits up to two seconds for the expected value and records the observed value. This can exercise overlap-driven rules without relying on keyboard input.

```json
[
  {"kind":"assert_property","target":"game_mode","property":"checkpoints_passed","equals":0},
  {"kind":"move_pawn","location":[600,0,200]},
  {"kind":"assert_overlap","tag":"checkpoint_1","equals":true},
  {"kind":"assert_property","target":"game_mode","property":"checkpoints_passed","equals":1}
]
```

Pass the array as `--steps` JSON to `verify-startup` or as the action's `steps` argument. The example assumes the GameMode exposes the named counter and the level contains the tagged checkpoint.

For an existing level actor, use its exact `path` from `level.inspect`. Pass it as `actor_path` on `assert_overlap` or inside `target` on `assert_property`. The harness resolves the corresponding actor in the current Play world. Use tags for actors that only exist at runtime or when their editor path is unavailable.

Use `capture_property` with a property name and target to record a numeric value. After the tested action, use `assert_property_delta` on the same actor and property. It compares the current value minus the most recent capture using `operator: "gte"` or `"lte"` and a signed `value`. A failed check reports the before value, after value and observed delta.

The task agent can freeze this action as an acceptance criterion before editing the project, then run it in its own batch when the plan is ready for verification. Use `path: "game_mode"` with `operator: "equals"` and the expected class path. Command success also requires every requested Play step to pass. A standalone document can be supplied to `ask --verify-json` for an explicit Play check. Research, reconciliation and read-only tasks continue to use inspection commands.

A request such as “Проверь в Play, что режим запускается” uses inspection and an isolated Play check. It skips the editing phase. The explicit `--read-only` option limits the task to inspection, including when the request mentions Play.

`input_action` injects one sample into an existing Enhanced Input Action on the local player. Supply an asset path and a normalized XYZ value such as `[1,0,0]` for a button press. Use a following assertion to check the gameplay effect. `assert_pawn_displacement` compares the same Pawn's position with its position immediately before the latest input sample. Choose `horizontal` or `distance` for magnitude, or `z` for upward displacement. A later `move_pawn` invalidates the baseline. This tests the action and game logic; it does not exercise the physical key binding or a held input.

## Deliberate exclusions

The harness does not expose arbitrary Python, shell execution, asset deletion, Blueprint replacement, or bulk destructive operations. UE 5.8's native Unreal MCP can be enabled alongside the harness for interactive tool discovery, but the JSON executor remains the deterministic batch and audit layer.
- `blueprint.edit` supports `add_variable` for native Blueprint member variables. Required fields: `name` and `variable_type`. Supported basic types: `bool`, `byte`, `int`, `int64`, `float`, `double`, `string`, `name`, `text`. The operation rejects empty names, unsupported types, and native insertion failures before reporting success; variable access nodes require the variable to exist and be Blueprint-visible.

`collision.boxes`, when present, lists the actual BodySetup box shapes in mesh-local centimeters with `center`, `rotation` ([pitch,yaw,roll]) and full `size`. The field is emitted only after confirming every other simple shape array is empty. Actor transform must be applied to obtain world geometry. Unreadable or mixed geometry omits the field. Direct BodySetup inspection also supports fresh-process commandlet verification.

## umg
<!-- spacing 0 0 0 -->
Create the Widget Blueprint, add one root then children, inspect widgets and slots. Use assert_widget with the generated _C class and a named child in Play.

## widget-component
<!-- spacing 1 0 0 -->
For a local HUD add <<component>> via blueprint.edit, set widget_class using {"$type":"class","path":"/Game/UI/Panel.Panel_C"} with the actual inspected generated class path. Use ShowWidget, HideWidget, SetLabel.

## states
<!-- spacing 0 0 0 -->
Configure an actor component, inspect rules, connect SendSignal and OnStateChanged. In Play invoke_event SendSignal with arguments {"Signal":"Activate"}, component_name, accepted, and effects checking current_state and transition_count. Use wait_state for timers.

## event-parameters
<!-- spacing 0 0 0 -->
blueprint.graph.add_event_input adds a typed parameter to an existing Custom Event. Use its inspected GUID, parameter_name and parameter_type. Compile the owner, inspect callers, then connect value pins or set distinct defaults at call sites. Execution links alone do not transfer values. Check for unconnected value nodes before finishing.

## refresh-call-pins
<!-- spacing 1 0 0 -->
If caller pins are stale, use blueprint.graph.refresh_node with the call GUID, then inspect again.

## blueprint-variables
<!-- spacing 0 0 0 -->
blueprint.edit add_variable: variable_type is the element type, container=array, For existing variables use conflict_mode=reuse without instance_editable to preserve settings. Only use conflict_mode=update to change instance_editable, including false. Set defaults via set_class_property with compile=true. Vector arrays use [{"x":1,"y":2,"z":3}]. Verify via blueprint.inspect properties. For KismetArrayLibrary function_call connect TargetArray before dependent pins.

## collision-presets
<!-- spacing 0 0 0 -->
For a named preset on a Blueprint primitive use blueprint.edit operation set_collision_profile with component_name and profile. Replacing body_instance can reset the preset to Custom. Verify blueprint.inspect components[].collision_profile_name after compilation.

## input-event
<!-- spacing 0 0 0 -->
Use enhanced_input_action with action set to the InputAction asset path in an input-capable EventGraph. Wire the trigger and value pins to behavior. Verify blueprint.graph.inspect connections using from.input_action, from.pin, to.function_name and to.pin. Inspect actual pins before connecting.

## local-input
<!-- spacing 0 0 0 -->
Add this component on a Pawn to apply its context for the local player on possession. It removes its own mapping on controller change or EndPlay. Do not duplicate registration. Use a dedicated context. Verify blueprint.inspect with component_name and properties, then assert_mapping_context in Play before and after release_pawn and repossess_pawn.

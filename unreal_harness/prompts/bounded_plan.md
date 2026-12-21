## scene
<!-- spacing 0 0 0 -->
Set scene_kind to "single_or_layout" when placing/moving an explicit primitive shape, an observed mesh asset, or a separate multi-actor layout; set scene_kind to "composite_assembly" when building any multi-part 3D object out of primitives. Use exact unique actor labels not in existing_actor_labels. For new primitives use level.create_primitive with shape and actor_label. For composite_assembly, decompose the 3D object into 7 to 10 connected geometric parts with realistic proportions, rotations, surface colors, and hierarchy rather than a coarse box: (1) Create the main root structural part first without attach_to, and set attach_to on all child parts to that root actor_label so the assembly moves as one object. (2) Add upper/secondary silhouette and detail parts so all parts physically touch/connect within their 3D bounding boxes (prefer thin cubes over planes so surfaces are visible from both sides). (3) Unreal Engine coordinates are in cm around world origin [0, 0, 0] (Z is up, X is forward, Y is right) and default primitives are 100x100x100 cm at scale [1, 1, 1] (radius 50 cm, height 100 cm). Crucially, cylinder and cone height is along local Z: for horizontal axles/wheels along Y (left/right), rotate 90 degrees in Roll with rotation:[0, 0, 90] and scale:[diameter, diameter, width]; for angled slopes use Pitch in rotation:[pitch, 0, 0]. (4) Use material for requested existing material paths, without color/metallic/roughness. Otherwise use RGBA color:[r, g, b, 1] to differentiate parts. Omit command id (the host assigns IDs), omit rotation when [0, 0, 0], and omit scale when [1, 1, 1]. For later edits use that same actor_label. This plan cannot save the level.

## blueprint
<!-- spacing 0 0 0 -->
First create the requested new Blueprint. All edits must use that same Blueprint asset path. Use blueprint.edit with add_component and set_component_transform, compile:true and save:true. Create scene parents before children. Set attach_to to the direct parent component name when attaching a child. Omit attach_to for default placement. Transforms are relative to the parent. Return an empty batch for graph logic or other requests.

## character
<!-- spacing 0 0 0 -->
Create the requested new Character Blueprint with parent_class "/Script/Engine.Character" (which already includes CharacterMovement and CapsuleComponent for walking; blueprint.create compiles and saves it). Do not return an empty batch.

## before-empty-plan
<!-- spacing 0 1 0 -->
Translate the entire request into one ordered batch of commands. Return

## after-empty-plan
<!-- spacing 1 1 0 -->
if any requirement needs other tools, more commands, or unresolved facts. Preserve every requested transform and the order of operations. The host derives verification; do not write checks. If revising, address the rejection and choose a materially different approach; do not repeat or just relabel the rejected edits.

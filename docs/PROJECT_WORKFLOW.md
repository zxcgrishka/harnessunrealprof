# Project authoring and C++ workflows

The stock backend registry exposes subsystem operations when the required native classes are available. Query `backend.capabilities`, then `backend.describe` for the operation schema. All mutations use `backend.operation` with `operation=mutate`. They reject existing destination packages. Save created assets explicitly and verify persistence using the normal task acceptance path.

| Backend | Supported operations |
| --- | --- |
| `unreal.sequencer` | `sequence.create` with playback range and exact existing actor paths, `sequence.inspect` with bindings and track types |
| `unreal.niagara` | `asset.create` using the native Niagara factory, `asset.from_template`, typed `asset.inspect` |
| `unreal.umg` | `asset.create` using WidgetBlueprintFactory and UserWidget parent, `asset.from_template`, typed `asset.inspect` |
| `unreal.control_rig` | `asset.create` using ControlRigBlueprintFactory, optional named float variables and VM compilation, `asset.from_template`, typed `asset.inspect` with native variable descriptions |

Factory creation produces a starting asset. Niagara emitters and modules, UMG widget trees and bindings, and Control Rig graph programs need further authoring. These adapters do not establish runtime behavior or provide general graph editing. Sequencer bindings retain references to existing actors, whose maps must also be saved.

```json
{"backend":"unreal.control_rig","operation":"mutate","payload":{"tool":"asset.create","package_path":"/Game/Aurora/CR_Drone","float_variables":{"Speed":3.5}}}
```

## C++ source changes

`scripts/run_project_workflow.py` is an explicit host CLI for trusted projects on Windows. It edits existing C++ files in a selected project Source directory, invokes UnrealBuildTool through dotnet, and optionally runs a named automation suite. Project builds and tests execute project code with the caller's permissions. No model action starts this host workflow.

Provide a JSON array containing project-relative file paths, SHA-256 hashes of original file bytes, and exact UTF-8 replacements. Each original string must occur exactly once. Source file extensions are limited to `.cpp`, `.h`, `.hpp` and `.inl`. Files must be inside the selected Source scope. All edits validate before writes. Existing line endings outside replacement bytes remain intact. A stale hash stops application.

```json
[{"path":"Source/Game/Actor.cpp","sha256":"REPLACE_WITH_ORIGINAL_FILE_SHA256","old":"Speed = 100.0f","new":"Speed = 200.0f"}]
```

Preview validates the manifest and emits before/after hashes without writing source files or running builds.

```powershell
python scripts/run_project_workflow.py --project C:/Projects/Game/Game.uproject --engine "C:/Program Files/Epic Games/UE_5.8" --edits-json edits.json --source-scope Source/Game --output Saved/source-preview.json
```

Apply requires an explicit build target. Compiler output and exit codes are included in the report. Build failures retain edited sources for inspection and correction. Submit a new manifest against the current file hashes to correct compiler errors and repeat the workflow.

```powershell
python scripts/run_project_workflow.py --project C:/Projects/Game/Game.uproject --engine "C:/Program Files/Epic Games/UE_5.8" --edits-json edits.json --source-scope Source/Game --apply --build-target GameEditor --test-prefix Game.Unit --output Saved/build-tests.json
```

Without an edit manifest the same command can build or retest the current source. Test success requires a nonempty Unreal automation report where every test has `Success` state. A zero process exit without that report fails verification. The report embeds test evidence before the temporary export directory is removed. Default process timeout is 900 seconds and can be set with `--timeout`.

The source workflow limits changed paths and verifies reviewed bytes. It cannot provide a filesystem transaction against unrelated simultaneous writers. Avoid editing the same files while applying a manifest. Rendering and GPU-dependent tests may need a separate run because the automation commandlet uses `-NullRHI`.

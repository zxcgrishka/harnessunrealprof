import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parents[1] / 'templates/unreal-project/Content/Python'))
from backend_registry import BackendError, BackendRegistry, register_authoring_backends


class Sequence:
    def __init__(self, name):
        self.name, self.start, self.end, self.bindings = name, 0, 0, []
    def get_path_name(self): return self.name + '.' + self.name.rsplit('/', 1)[1]
    def get_class(self): return types.SimpleNamespace(get_path_name=lambda: '/Script/LevelSequence.LevelSequence')
    def set_playback_start(self, frame): self.start = frame
    def set_playback_end(self, frame): self.end = frame
    def get_playback_start(self): return self.start
    def get_playback_end(self): return self.end
    def get_bindings(self): return self.bindings
    def add_possessable(self, actor):
        self.bindings.append(types.SimpleNamespace(get_name=lambda: actor.get_path_name(), get_id=lambda: 'id', get_tracks=list))


class AuthoringTests(unittest.TestCase):
    def setUp(self):
        self.assets, self.changed = {}, []
        self.actor = types.SimpleNamespace(get_path_name=lambda: '/Game/Map.Map:PersistentLevel.Actor')
        def create(name, folder, cls, factory):
            result = cls(folder + '/' + name)
            self.assets[folder + '/' + name] = result
            return result
        tools = types.SimpleNamespace(create_asset=create, duplicate_asset=lambda name, folder, template: create(name, folder, type(template), None))
        self.ue = types.SimpleNamespace(LevelSequence=Sequence, LevelSequenceFactoryNew=lambda: object(),
            AssetToolsHelpers=types.SimpleNamespace(get_asset_tools=lambda: tools),
            EditorAssetLibrary=types.SimpleNamespace(does_asset_exist=lambda path: path in self.assets),
            load_asset=lambda path: self.assets.get(path), EditorActorSubsystem=object(),
            get_editor_subsystem=lambda cls: types.SimpleNamespace(get_all_level_actors=lambda: [self.actor]))
        self.registry = BackendRegistry()
        register_authoring_backends(self.registry, self.ue, self.changed.append)

    def test_create_readback_and_conflict(self):
        payload = {'tool': 'sequence.create', 'package_path': '/Game/Aurora/LS_Test', 'start_frame': 10, 'end_frame': 50,
                   'actor_paths': [self.actor.get_path_name()]}
        result = self.registry.mutate('unreal.sequencer', payload)
        self.assertEqual((result['start_frame'], result['end_frame']), (10, 50))
        self.assertEqual(len(result['bindings']), 1)
        self.assertEqual(self.changed, ['/Game/Aurora/LS_Test.LS_Test'])
        with self.assertRaises(BackendError): self.registry.mutate('unreal.sequencer', payload)
        self.assertEqual(len(self.changed), 1)

    def test_invalid_payload_rejected_before_creation(self):
        for overrides in ({'package_path': '/Game/../Outside'}, {'actor_paths': ['missing']}, {'end_frame': True},
                          {'start_frame': 12, 'end_frame': 10}, {'python': 'anything'}, {'actor_paths': [self.actor.get_path_name()] * 2}):
            with self.subTest(overrides=overrides), self.assertRaises(BackendError):
                self.registry.mutate('unreal.sequencer', dict({'tool': 'sequence.create', 'package_path': '/Game/Test'}, **overrides))
        self.assertEqual(self.assets, {})
        self.assertEqual(self.changed, [])

    def test_typed_template_and_wrong_class(self):
        class Niagara: pass
        self.ue.NiagaraSystem = Niagara
        registry = BackendRegistry()
        register_authoring_backends(registry, self.ue, self.changed.append)
        self.assets['/Game/Source'] = Sequence('/Game/Source')
        with self.assertRaises(BackendError):
            registry.mutate('unreal.niagara', {'tool': 'asset.from_template', 'package_path': '/Game/Copy', 'template_path': '/Game/Source'})
        self.assertNotIn('/Game/Copy', self.assets)
        self.assertNotIn('unreal.umg', [a['backend_id'] for a in registry.capabilities()])

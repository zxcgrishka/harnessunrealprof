import unittest
from types import SimpleNamespace

from test_runtime_discovery import functions
from unreal_harness.unreal.contracts.action_contract import validate_arguments


class MeshGeometryTests(unittest.TestCase):
    def test_bare_mesh_is_not_geometry(self):
        args = {'folder': '/Game', 'name': 'SM_Test', 'class': '/Script/Engine.StaticMesh'}
        with self.assertRaisesRegex(ValueError, 'asset.duplicate'):
            validate_arguments('asset.create', args)
        validate_arguments('asset.create', dict(args, conflict_mode='reuse'))
        validate_arguments('asset.create', dict(args, **{'class': '/Script/EnhancedInput.InputAction'}))

    def test_duplicate_only_exposes_basic_shapes_as_engine_sources(self):
        args = {'source': '/Engine/BasicShapes/Cube.Cube', 'destination': '/Game/Example'}
        validate_arguments('asset.duplicate', args)
        for invalid in (dict(args, source='/Engine/Other/Cube'), dict(args, destination=args['source'])):
            with self.assertRaises(ValueError):
                validate_arguments('asset.duplicate', invalid)

    def test_mesh_readback_in_commandlet_without_editor_subsystem(self):
        class Mesh:
            def get_num_lods(self):
                return 0

        read = functions({'static_mesh_geometry'}, unreal=SimpleNamespace(StaticMesh=Mesh))['static_mesh_geometry']
        self.assertEqual(read(object()), {})
        self.assertEqual(read(Mesh()), {'lod_count': 0, 'lod0_vertices': 0, 'lod0_triangles': 0})
        mesh = Mesh()
        mesh.get_num_lods = lambda: 1
        mesh.get_num_vertices = lambda index: 24
        mesh.get_num_triangles = lambda index: 12
        self.assertEqual(read(mesh), {'lod_count': 1, 'lod0_vertices': 24, 'lod0_triangles': 12})

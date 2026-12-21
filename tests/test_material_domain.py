import unittest

from unreal_harness.unreal.materials.parameters import (
    base_parameters, destination_available, instance_accepts_parameters,
    observed_parameters, parameter_values,
)


class MaterialDomainTests(unittest.TestCase):
    def test_creation_parameters_follow_the_editor_readback_contract(self):
        parameters = base_parameters({'roughness': 0.75})
        self.assertEqual(list(parameter_values(parameters)), [
            ('scalar', 'Metallic', 0.0),
            ('scalar', 'Roughness', 0.75),
            ('vector', 'BaseColor', [0.18, 0.2, 0.22, 1.0]),
        ])
        self.assertEqual(
            observed_parameters({'static_switch_parameters': [{'name': 'UseDetail', 'value': False}]}, 'static_switch'),
            {'UseDetail': False},
        )

    def test_update_requires_an_existing_instance_and_matching_parameter_kind(self):
        inspection = {
            'class': '/Script/Engine.MaterialInstanceConstant',
            'scalar_parameters': [{'name': 'Strength', 'value': 0.3}],
        }
        self.assertTrue(instance_accepts_parameters(inspection, {'scalar': {'Strength': 0.7}}))
        self.assertFalse(instance_accepts_parameters(inspection, {'vector': {'Strength': [1, 0, 0, 1]}}))
        self.assertFalse(instance_accepts_parameters(dict(inspection, **{'class': '/Script/Engine.Material'}),
                                                    {'scalar': {'Strength': 0.7}}))

    def test_truncated_catalog_cannot_establish_a_free_destination(self):
        self.assertFalse(destination_available({'truncated': True}, '/Game/M_Test'))
        self.assertFalse(destination_available({'assets': ['/Game/M_Test.M_Test']}, '/Game/M_Test'))
        self.assertTrue(destination_available({'assets': ['/Game/M_Other.M_Other']}, '/Game/M_Test'))

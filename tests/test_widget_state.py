import copy
import json
import math
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from test_runtime_discovery import functions
from unreal_harness.unreal.contracts.action_contract import (
    ActionValidationError, CONTRACT_FINGERPRINT, describe_contract, validate_arguments,
)
from unreal_harness.unreal.contracts.compatibility import runtime_catalog, validate_runtime_commands


class WidgetStateTests(unittest.TestCase):
    def test_widget_edits_require_an_operation_and_payload(self):
        args = dict(blueprint='/Game/UI/WBP_Status', operations=[
            {'operation': 'add', 'name': 'Root', 'class': '/Script/UMG.VerticalBox'},
            {'operation': 'add', 'name': 'Status', 'parent': 'Root', 'class': '/Script/UMG.TextBlock'},
            {'operation': 'set', 'name': 'Status', 'properties': {'Text': 'Online'}},
        ])
        validate_arguments('blueprint.widget.edit', args)
        for operation in (dict(operation='set', name='Status'), dict(operation='reparent', name='Status'),
                          dict(operation='remove', name='Root', parent='Status')):
            with self.subTest(operation=operation), self.assertRaises(ActionValidationError):
                validate_arguments('blueprint.widget.edit', dict(args, operations=[operation]))

    def test_state_configuration_detects_ambiguous_or_unreachable_rules(self):
        edge = dict(source='Idle', signal='Start', target='Active', delay=1)
        args = dict(blueprint='/Game/BP_Device', component_name='Lifecycle', initial_state='Idle',
                    transitions=[edge, dict(source='Active', signal='Stop', target='Off')])
        validate_arguments('blueprint.state.configure', args)
        for bad in [dict(edge, source='idle', delay=0), dict(edge, signal='Other'),
                    dict(edge, source='Unreachable'), dict(edge, source='Active', required_flags=['A'], blocked_flags=['a'])]:
            with self.subTest(edge=bad), self.assertRaises(ActionValidationError):
                validate_arguments('blueprint.state.configure', dict(args, transitions=[edge, bad]))
        with self.assertRaises(ActionValidationError):
            validate_arguments('blueprint.state.configure', dict(args, initial_flags=['Ready', 'ready']))

    def test_bridge_filter_does_not_change_the_global_contract(self):
        name = 'gameplay.verify_startup'
        original = copy.deepcopy(describe_contract([name]))
        _, schemas = runtime_catalog(dict(contract_fingerprint=CONTRACT_FINGERPRINT,
                                           behavior_bridge_available=False), [name], None)
        args = dict(world='/Game/Test', pawn='/Script/Engine.DefaultPawn', game_mode='/Script/Engine.GameModeBase',
                    steps=[dict(kind='assert_widget', widget_class='/Game/UI/WBP.WBP_C', widget_name='Label', text='A')])
        validate_arguments(name, args)
        with self.assertRaises(ValueError):
            validate_runtime_commands([dict(action=name, arguments=args)], schemas)
        args['steps'] = [dict(kind='wait_state', target='pawn', properties={'value': 1}, timeout=1)]
        validate_runtime_commands([dict(action=name, arguments=args)], schemas)
        self.assertEqual(original, describe_contract([name]))

    def test_event_fires_once_while_effects_are_pending_and_times_out(self):
        def require(condition, message, *_):
            if not condition:
                raise ValueError(message)

        actor = Mock()
        actor.get_editor_property.side_effect = [True, 1.0, False, False]
        invoke = Mock(return_value=json.dumps(dict(success=True, accepted=True)))
        api = SimpleNamespace(Name=str, Text=str, UnrealCodexBehavior=SimpleNamespace(invoke_play_event=invoke))
        advance = functions(['advance_play_step', 'observe_play_state'], unreal=api, require=require,
                            json=json, math=math, play_state_target=lambda *_: actor,
                            object_path=lambda _: 'Device')['advance_play_step']
        step = dict(kind='invoke_event', event='SendSignal', arguments={'Signal': 'Start'}, accepted=True,
                    target='pawn', effects=[dict(target='pawn', properties={'count': 1})])
        state = {}
        self.assertIsNone(advance(None, step, [], state, 0))
        self.assertTrue(advance(None, step, [], state, 1)['passed'])
        invoke.assert_called_once()
        state = {}
        self.assertIsNone(advance(None, step, [], state, 2))
        self.assertFalse(advance(None, step, [], state, 4)['passed'])
        self.assertEqual(invoke.call_count, 2)

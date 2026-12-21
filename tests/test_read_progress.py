import copy
import unittest

from unreal_harness.recovery.read_progress import partition_read_commands, repeated_read_evidence


def command(action='blueprint.graph.inspect', **arguments):
    return dict(id='q', action=action, arguments=arguments or {'blueprint': '/Game/BP'})


def observation(cmd=None, **flags):
    cmd = cmd or command()
    return dict(phase='action', document={'commands': [cmd]},
                result=dict(success=True, commands=[dict(id=cmd['id'], success=True,
                            data=dict(nodes=[{'guid': 'A'}], pins=[], connections=[]), **flags)]))


class RepeatedReadTests(unittest.TestCase):
    def test_graph_aliases_bind_to_one_read_but_distinct_graphs_do_not(self):
        history = [observation(command(blueprint='/Game/BP.BP'))]
        same = command(blueprint='/Game/BP', graph='EventGraph', conflict_mode='reuse')
        self.assertIsNotNone(repeated_read_evidence([same], history))
        for path, graph in [('/Game/BP.Other', 'EventGraph'), ('/Game/BP', 'OtherGraph')]:
            self.assertIsNone(repeated_read_evidence([command(blueprint=path, graph=graph)], history))

    def test_graph_feedback_retains_binding_without_repeating_payload(self):
        history = [observation()]
        original = copy.deepcopy(history)
        batch = [dict(command(), id='new')]
        result = repeated_read_evidence(batch, history)
        row = result['observations'][0]
        self.assertEqual(row['history_index'], 0)
        self.assertEqual(row['command_id'], 'q')
        self.assertEqual(row['arguments'], batch[0]['arguments'])
        self.assertEqual(row['summary']['nodes_count'], 1)
        self.assertNotIn('data', row)
        self.assertEqual(history, original)

    def test_mutation_invalidates_even_failed_or_unknown_result(self):
        for result in ({}, {'success': False}, {'success': True}):
            history = [observation(), dict(document=dict(commands=[command('blueprint.compile')]), result=result)]
            self.assertIsNone(repeated_read_evidence([command()], history))
            history.append(observation())
            self.assertIsNotNone(repeated_read_evidence([command()], history))

    def test_no_interception_for_failed_skipped_or_preflight_evidence(self):
        for flags in ({'success': False}, {'skipped': True}):
            entry = observation()
            entry['result']['commands'][0].update(flags)
            self.assertIsNone(repeated_read_evidence([command()], [entry]))
            self.assertIsNone(repeated_read_evidence([command()], [observation(), entry]))
        for location in ('document', 'result'):
            entry = observation()
            entry[location]['dry_run'] = True
            self.assertIsNone(repeated_read_evidence([command()], [entry]))

    def test_phase_arguments_new_queries_and_live_calls_execute(self):
        history = [observation()]
        for cmd in (command(blueprint='/Game/Other'), command('gameplay.verify_startup'),
                    command('backend.operation'), command('level.inspect'), command('object.call')):
            self.assertIsNone(repeated_read_evidence([cmd], history))
        self.assertIsNone(repeated_read_evidence([command()], history, phase='reconcile'))
        self.assertIsNone(repeated_read_evidence([command()], history, phase='acceptance'))
        self.assertIsNone(repeated_read_evidence([command(), command('asset.search', path='/Game')], history))

    def test_duplicate_requests_in_batch_emit_one_reference(self):
        result = repeated_read_evidence([command(), dict(command(), id='other')], [observation()])
        self.assertEqual(len(result['observations']), 1)

    def test_content_listing_allows_one_confirmation(self):
        cmd = command('content.list', path='/Game')
        entry = observation(cmd)
        self.assertIsNone(repeated_read_evidence([cmd], [entry]))
        self.assertIsNotNone(repeated_read_evidence([cmd], [entry, entry]))

    def test_partial_batch_retains_novel_read_and_exact_evidence(self):
        old = command()
        new = dict(command(blueprint='/Game/Other'), id='other')
        history = [observation(old)]
        original = copy.deepcopy(history)
        kept, feedback = partition_read_commands([new, old], history)
        self.assertEqual(kept, [new])
        self.assertEqual(feedback['repeated_command_ids'], ['q'])
        self.assertEqual(feedback['observations'][0]['history_index'], 0)
        self.assertFalse(feedback['confirmed_repeat'])
        self.assertEqual(history, original)

    def test_alternating_batches_use_two_snapshots_to_confirm_stagnation(self):
        a = command()
        b = dict(command(blueprint='/Game/Other'), id='b')
        history = [observation(a), observation(b), observation(a), observation(b)]
        kept, feedback = partition_read_commands([b, a], history)
        self.assertEqual(kept, [])
        self.assertTrue(feedback['confirmed_repeat'])
        self.assertEqual([r['history_index'] for r in feedback['observations']], [3, 2])

    def test_reference_conditions_and_live_calls_preserve_entire_document(self):
        base = command()
        variants = [dict(base, condition={'unexpected': True}),
                    dict(base, depends_on=['q']),
                    dict(base, arguments={'blueprint': {'$ref': 'q.blueprint'}}),
                    command('gameplay.verify_startup'), command('blueprint.compile')]
        for variant in variants:
            batch = [base, dict(variant, id='dependent')]
            kept, feedback = partition_read_commands(batch, [observation(base)])
            self.assertEqual(kept, batch)
            self.assertIsNone(feedback)

    def test_world_reads_are_always_fresh_without_replaying_independent_asset_reads(self):
        base = command()
        world = dict(command('gameplay.inspect_level'), id='world')
        kept, feedback = partition_read_commands([base, world], [observation(base), observation(world)])
        self.assertEqual(kept, [world])
        self.assertEqual(feedback['repeated_command_ids'], ['q'])

    def test_partial_results_do_not_hide_novel_evidence_or_failed_reads(self):
        a = command()
        b = dict(command(blueprint='/Game/Other'), id='b')
        failed = observation(b)
        failed['result']['commands'][0]['success'] = False
        kept, feedback = partition_read_commands([a, b], [observation(a), failed])
        self.assertEqual(kept, [b])
        self.assertEqual(feedback['repeated_command_ids'], ['q'])

    def test_mutation_and_resume_freshness_barriers_allow_new_observations(self):
        a = command()
        mutation = dict(document={'commands': [command('blueprint.compile')]}, result={'success': False})
        for history in ([], [observation(), mutation]):
            self.assertEqual(partition_read_commands([a], history), ([a], None))

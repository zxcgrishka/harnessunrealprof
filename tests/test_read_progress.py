import copy
import unittest

from unreal_harness.read_progress import repeated_read_evidence


def command(action='blueprint.graph.inspect', **arguments):
    return dict(id='q', action=action, arguments=arguments or {'blueprint': '/Game/BP'})


def observation(cmd=None, **flags):
    return dict(phase='action', document={'commands': [cmd or command()]},
                result=dict(success=True, commands=[dict(id='q', success=True,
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

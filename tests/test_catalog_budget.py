import unittest

from unreal_harness.unreal.contracts.action_contract import describe_contract
from unreal_harness.context.catalog_budget import CatalogBudgetError, catalog_cost, catalog_limit, select_catalog
from unreal_harness.providers.profile import profile


class CatalogBudgetTests(unittest.TestCase):
    def test_large_context_grows_beyond_six_without_exposing_entire_catalog(self):
        catalog = describe_contract()
        settings = profile({'context_budget': 300000})
        selected = select_catalog(catalog, [], settings)
        self.assertGreater(len(selected), 6)
        self.assertLess(len(selected), len(catalog))
        self.assertLessEqual(sum(map(catalog_cost, selected)), 24000)
        self.assertGreater(catalog_limit(catalog, settings), 6)

    def test_explicit_limit_and_priority_preserved(self):
        catalog = describe_contract()
        settings = profile({'context_budget': 300000})
        names = ['blueprint.graph.connect', 'blueprint.graph.inspect']
        selected = select_catalog(catalog, names, settings, pinned=names, explicit_limit=6)
        self.assertEqual([meta['name'] for meta in selected[:2]], names)
        self.assertEqual(len(selected), 6)
        self.assertEqual(catalog_limit(catalog, settings, explicit_limit=6), 6)

    def test_priority_contract_survives_for_request_wide_compaction(self):
        catalog = [dict(name='large', arguments_schema={'description': 'x' * 60000}),
                   dict(name='small', arguments_schema={})]
        selected = select_catalog(catalog, ['large', 'small'], profile())
        self.assertEqual([meta['name'] for meta in selected], ['large'])
        selected = select_catalog(catalog, ['small', 'large'], profile())
        self.assertEqual([meta['name'] for meta in selected], ['small'])
        with self.assertRaisesRegex(CatalogBudgetError, 'large'):
            select_catalog(catalog, [], profile(), pinned=['large'])

    def test_small_server_and_large_state_reduce_budget(self):
        catalog = describe_contract()
        large = profile({'context_budget': 300000})
        small = profile({'context_budget': 300000, 'server_context': 8192})
        self.assertLess(len(select_catalog(catalog, [], small)), len(select_catalog(catalog, [], large)))
        exhausted = select_catalog(catalog, ['blueprint.graph.connect'], small, {'history': 'x' * 20000})
        self.assertEqual([meta['name'] for meta in exhausted], ['blueprint.graph.connect'])
        with self.assertRaises(CatalogBudgetError):
            select_catalog(catalog, [], large, pinned=[c['name'] for c in catalog[:3]], explicit_limit=2)

    def test_unknown_actions_cannot_expand_runtime_and_inputs_unchanged(self):
        settings = profile()
        catalog = [dict(name='inspect', arguments_schema={})]
        selected = select_catalog(catalog, ['absent'], settings, pinned=['absent', 'inspect', 'inspect'])
        self.assertEqual(selected, catalog)
        self.assertEqual(len(catalog), 1)
        self.assertEqual(settings['catalog_size'], 6)
        for value in (0, -1, True):
            with self.assertRaises(ValueError):
                select_catalog(catalog, [], settings, explicit_limit=value)

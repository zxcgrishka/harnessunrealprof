import unittest

from scripts.agent_metrics import summarize


class MetricsTests(unittest.TestCase):
    def test_metering_and_regression_require_complete_evidence(self):
        ledger = dict(primary=dict(input=12, output=8, cost=0.1), worker=dict(input=10, output=5, cost=0.2))
        row = dict(success=False, agent_result=dict(success=True, inference=ledger),
                   reopen=dict(status='completed', success=False),
                   release_evidence=dict(model_responses=2, native_confirmations=[
                       dict(audit_path='audit.json', commands=[dict(success=True)])]))
        report = dict(mode='B+C: real inference', model_inference_tested=True, cases=[row])
        metrics = summarize(report)
        self.assertEqual(metrics['total_tokens'], 35)
        self.assertAlmostEqual(metrics['token_cost_usd'], 0.3)
        self.assertEqual(metrics['regression'], 1)
        ledger['worker'].update(unmetered=1, cost=None)
        self.assertIsNone(summarize(report)['total_tokens'])
        self.assertIsNone(summarize(report)['token_cost_usd'])

    def test_fixture_cannot_count_as_live(self):
        report = dict(mode='fixture', model_inference_tested=True, cases=[dict(success=True)])
        metrics = summarize(report)
        self.assertEqual(metrics['live_verified'], 0)
        self.assertIsNone(metrics['completion'])
        self.assertIsNone(metrics['token_cost_usd'])

    def test_live_requires_model_and_native_evidence(self):
        row = dict(success=False, agent_result=dict(success=True), elapsed_seconds=4,
                   release_evidence=dict(model_responses=1, native_confirmations=[
                       dict(audit_path='audit.json', commands=[dict(success=True)])]))
        report = dict(mode='B+C: real inference', model_inference_tested=True, cases=[row, dict(success=True)])
        metrics = summarize(report)
        self.assertEqual(metrics['live_verified'], 1)
        self.assertEqual(metrics['completion'], 0)
        self.assertEqual(metrics['false_success'], 1)
        self.assertEqual(metrics['mean_seconds'], 4)
        self.assertIsNone(metrics['autonomy'])


if __name__ == '__main__':
    unittest.main()

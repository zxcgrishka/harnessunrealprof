"""Summarize saved evaluation reports without running models or Unreal."""
import argparse
import json
from pathlib import Path


def summarize(report):
    rows = report.get('cases', [])
    live = report.get('model_inference_tested') is True and str(report.get('mode', '')).startswith('B+C:')
    eligible = []
    for row in rows:
        e = row.get('release_evidence') or {}
        native = any(c.get('audit_path') and c.get('commands') for c in e.get('native_confirmations', []))
        if live and e.get('model_responses', 0) > 0 and native:
            eligible.append(row)
    def rate(values):
        return sum(values) / len(values) if values else None
    passed = [r['success'] for r in eligible if isinstance(r.get('success'), bool)]
    autonomous = []
    false_success = []
    for r in eligible:
        result = r.get('agent_result') or {}
        events = r.get('events')
        intervention = (r.get('behavior_evidence') or {}).get('intervention')
        if isinstance(events, list) and events:
            intervention = any(e.get('kind') in {'clarification_requested', 'approval_required', 'operator_pause'}
                               for e in events)
        if isinstance(intervention, bool):
            autonomous.append(r.get('success') is True and not intervention)
        if isinstance(result.get('success'), bool) and isinstance(r.get('success'), bool):
            false_success.append(result['success'] and not r['success'])
    times = [r['elapsed_seconds'] for r in eligible if isinstance(r.get('elapsed_seconds'), (int, float))]
    recovery = []
    loops = []
    regressions = []
    costs = []
    tokens = []
    for row in eligible:
        evidence = row.get('behavior_evidence') or {}
        if isinstance(evidence.get('recovered'), bool):
            recovery.append(evidence['recovered'])
        elif evidence.get('recovery_attempted') is True:
            recovery.append(row.get('success') is True)
        if isinstance(evidence.get('loop_detected'), bool):
            loops.append(evidence['loop_detected'])
        if isinstance(evidence.get('regression_detected'), bool):
            regressions.append(evidence['regression_detected'])
        elif (row.get('reopen') or {}).get('status') == 'completed' and isinstance(row['reopen'].get('success'), bool):
            regressions.append(not row['reopen']['success'])
        ledger = (row.get('agent_result') or {}).get('inference') or {}
        if ledger:
            if all(not r.get('unmetered') for r in ledger.values()):
                tokens.append(sum(r['input'] + r['output'] for r in ledger.values()))
            if all(isinstance(r.get('cost'), (int, float)) for r in ledger.values()):
                costs.append(sum(r['cost'] for r in ledger.values()))
            continue
        usage = (row.get('agent_result') or {}).get('model_metrics') or {}
        if isinstance(usage.get('total_tokens'), int):
            tokens.append(usage['total_tokens'])
        # A monetary cost requires a reported price and currency.
        if isinstance(usage.get('cost_usd'), (int, float)):
            costs.append(usage['cost_usd'])
    return dict(total=len(rows), live_verified=len(eligible), excluded=len(rows)-len(eligible),
                completion=rate(passed), autonomy=rate(autonomous), false_success=rate(false_success),
                mean_seconds=sum(times)/len(times) if times else None,
                recovery=rate(recovery), loops=rate(loops), regression=rate(regressions),
                token_cost_usd=sum(costs) if costs and len(costs) == len(eligible) else None,
                total_tokens=sum(tokens) if tokens and len(tokens) == len(eligible) else None,
                note='null means insufficient evidence; live provenance is based on report records')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('report', type=Path)
    args = parser.parse_args()
    print(json.dumps(summarize(json.loads(args.report.read_text(encoding='utf-8-sig'))), indent=2))


if __name__ == '__main__':
    main()

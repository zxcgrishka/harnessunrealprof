"""Bound local tool lookup independently of native command/time limits."""
from ..security import signature


class DiscoveryBudget:
    def __init__(self, steps, inspection_rounds):
        self.base = min(steps, 2 * inspection_rounds)
        self.ceiling = self.base + min(steps, inspection_rounds)
        self.used = self.streak = self.progress = 0
        self.seen = set()

    def observe(self, result):
        """Only new, successful native facts break a lookup streak.

        Ignore request IDs, ordering and batch boundaries. Repackaging a
        previous result or varying the help query cannot earn more budget.
        """
        if not result.get('success') or result.get('dry_run'):
            return
        facts = {signature([item.get('action'), item['data']])
                 for item in result.get('commands', [])
                 if item.get('success') and not item.get('skipped') and item.get('data')}
        if facts - self.seen:
            if self.streak:
                self.progress += 1
            self.streak = 0
            self.seen.update(facts)

    def view(self, criteria):
        checks = {signature([c['command']['action'], c['command'].get('arguments', {})])
                  for c in criteria}
        complexity = max(0, len(checks) - 1)
        limit = min(self.ceiling, self.base + min(complexity, self.progress))
        # A burst of lookups without project evidence must yield to execution.
        burst = min(limit, 3 + min(2, complexity))
        return {'used': self.used, 'limit': limit, 'consecutive': self.streak,
                'focus': self.used >= limit or self.streak >= burst}

    def charge(self, criteria):
        if self.view(criteria)['focus']:
            return False
        self.used += 1
        self.streak += 1
        return True

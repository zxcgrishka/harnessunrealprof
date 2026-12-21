"""Run saved criteria against a fresh disk snapshot, without closing the live Editor."""
import argparse
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from unreal_harness.verification.reopen import verify_saved_state
from unreal_harness.session.store import load_task


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', required=True)
    parser.add_argument('--task', required=True)
    parser.add_argument('--editor')
    parser.add_argument('--timeout', type=float, default=180)
    args = parser.parse_args()
    state = load_task(args.project, args.task)
    result = verify_saved_state(args.project, state['criteria'], state['history'],
                                editor=args.editor, timeout=args.timeout)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result['success'] else 1


if __name__ == '__main__':
    sys.exit(main())

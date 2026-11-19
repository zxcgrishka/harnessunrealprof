# Local model modernization audit (2026-10-16)

Baseline includes the existing uncommitted memory, guidance and adaptive recovery work;
it is not the repository HEAD. Public entry points: `AgentRun.run` (batch),
`TaskAgent.run/resume` (observe/act/check), CLI and `interactive.configure`.

| Finding before this modernization | Source | Required change |
|---|---|---|
| 42 actions, 33 empty original descriptions; enriched catalog has none empty | action_contract.py, guidance.py | Put meaningful metadata in canonical contract |
| Empty arrays use maxItems=0/items={} | protocol.step_schema, providers.wire_schema | Avoid faulty decoder production; retain host constraints |
| json_object first, implicit text fallback | providers._request_safe | Schema first, bounded negotiation, explicit text permission |
| Action steps use generic arguments object | providers.next_step | Selected canonical argument schemas |
| Parser does not recognize standalone closing think tag | protocol.parse_content | Explicit final channel parsing and envelope validation |
| backend operation through ref classified as read | action_contract.is_mutating, validate_document | Reject dynamic permission discriminators; conservative classification |
| Repeated LLM routing | providers.next_step/_select_actions | Cache by relevant state and phase |
| First-N/first-800-char evidence compaction | providers.compact_observations | Preserve identifiers, explicit projection and archive references |
| No common editable local profile | interactive.py, cli.py | One validated profile through existing settings/CLI |
| Ordinary path requires several model calls | TaskAgent._run | Model intent + deterministic verified recipes through same executor |

## Baseline measurements

`py -X utf8 scripts/benchmark_local.py --output Saved/HarnessReadiness/modernization-baseline.json`
ran a real TaskAgent and provider request pipeline against a deterministic oracle
and simulated World advertising all 42 tools (graph bridge unavailable).
Folder `/Game/Target`: **6 model requests, 41,817 input characters including
response schema, 722 output characters, 3 steps, 4 executed native commands
(capabilities included, dry-run excluded), 0 recoveries, confirmed success**.
These are simulation measurements, not inference or Unreal latency. The historical
seven-call result is not reproduced by this fixture. Tokens were not measured.
Baseline unit suite: 270 passing tests from preceding recovery work.

The local API `127.0.0.1:1234` refused a connection during this audit.
LM Studio was not started. Installed runtime grammar support, actual Bonsai
quantization, reasoning options and allocated context cannot be established from
this unavailable server. Offline regressions are not evidence of runtime support.

## Subsequent live availability

The already running server became reachable later during this work, with
`prism-ml/bonsai-27b` Q1_0 loaded and 40,625 allocated context tokens (262,144
advertised maximum). Live probes confirmed a valid act with the wire-adapted
schema, and support for an exact `const: []` array. LM Studio was never launched
by the harness. Initial offline observations remain the baseline above.
See [LOCAL_MODELS.md](LOCAL_MODELS.md) for the implementation, measured comparisons
and separate real-inference results/limitations. Native Editor was closed.

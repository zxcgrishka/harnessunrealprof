"""Merge validated profile settings with explicitly supplied operator flags."""
from .providers.profile import DEFAULTS as PROFILE_DEFAULTS, profile as validate_profile


def apply_profile(args, arguments):
    if args.command in {'ask', 'resume', 'chat'} and args.model_profile is not None:
        raw_profile = args.model_profile
        configured = validate_profile(raw_profile)
        explicit = {word.split('=', 1)[0] for word in arguments if word.startswith('--')}
        for key, flag, attribute in [('max_steps', '--max-steps', 'max_steps'),
                                      ('task_timeout', '--task-timeout', 'task_timeout'), ('unreal_timeout', '--timeout', 'timeout')]:
            if key in raw_profile and flag not in explicit:
                setattr(args, attribute, configured[key])
        if '--max-commands' not in explicit and configured['max_commands_mode'] == 'fixed':
            args.max_commands = configured['max_commands']
        args.model_profile = dict(raw_profile)
        for key, flag, value in [('timeout', '--llm-timeout', args.llm_timeout), ('max_corrections', '--max-corrections', args.max_corrections)]:
            if flag in explicit:
                args.model_profile[key] = value
    if args.command in {'ask', 'resume', 'chat'} and any(
            arg.split('=', 1)[0] == '--max-steps' for arg in arguments):
        args.model_profile = dict(args.model_profile or {}, progress_step_cap=args.max_steps)

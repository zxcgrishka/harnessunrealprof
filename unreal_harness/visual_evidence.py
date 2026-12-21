"""Explicit visual-review intent and auditable viewport evidence."""
from __future__ import annotations

import re
import ipaddress
from urllib.parse import urlparse


SCENE_ACTIONS = frozenset({'level.create_primitive', 'level.spawn_actor',
                           'level.set_actor_transform', 'level.set_actor_property', 'gameplay.set_mode'})


def image_sharing_allowed(task, endpoint, profile=None):
    """Explicit appearance requests consent to the requested image analysis.

    Optional automatic external review needs image_sharing=true. A false
    setting always wins. Loopback endpoints keep local model workflows usable.
    """
    configured = (profile or {}).get('image_sharing')
    if configured is not None:
        return configured is True
    if requires_visual_review(task):
        return True
    try:
        hostname = urlparse(endpoint).hostname
        return hostname == 'localhost' or bool(hostname and ipaddress.ip_address(hostname).is_loopback)
    except ValueError:
        return False


def visual_review_policy(task, commands=(), *, profile=None, image_available=False,
                         vision_available=False, consent=True, milestone=False):
    """Decide whether a visual check is applicable and whether it can run.

    Automatic reviews are supplementary evidence. Explicit appearance requests
    require a verdict. The caller must pass actual image/model availability and
    the session's permission to send project images to the configured endpoint.
    """
    settings = profile or {}
    mode = settings.get('visual_review', 'auto')
    if mode not in {'auto', 'off', 'required'}:
        raise ValueError('Invalid visual_review mode')
    explicit = requires_visual_review(task)
    count = sum(isinstance(c, dict) and c.get('action') in SCENE_ACTIONS for c in commands)
    requested = explicit or mode != 'off' and (count >= 5 or (milestone or settings.get('continuous_vision')) and count > 0)
    required = explicit or requested and mode == 'required'
    result = {'requested': requested, 'required': bool(required), 'status': 'not_run',
              'reason': 'No scene milestone or explicit appearance request.'}
    if not requested:
        return result
    for ready, reason in ((consent, 'Image sharing is disabled for this session.'),
                          (image_available, 'No native viewport image is available.'),
                          (vision_available, 'The configured model has no confirmed image support.')):
        if not ready:
            return dict(result, status='unavailable', reason=reason)
    return dict(result, status='ready', reason='Review scene composition against the original request.')


def requires_visual_review(task: str) -> bool:
    """Recognize requests to inspect appearance, rather than ordinary scene edits."""
    if not isinstance(task, str):
        return False
    text = task.casefold()
    # Limit matching to clauses so a nearby negation does not negate another request.
    for clause in re.split(r"[.!?;\n]+", text):
        if re.search(r"\b(?:don't|do not|no need to)\s+(?:visually\s+)?(?:check|review|verify|inspect)|не\s+(?:нужно\s+|надо\s+)?(?:провер|смотр|оцени)", clause):
            continue
        inspect = re.search(r"\b(?:check|review|verify|inspect|assess|look at)\b|провер\w*|посмотр\w*|оцени\w*|убед\w*", clause)
        appearance = re.search(r"\b(?:visually|visual|appearance|viewport|screenshots?|screen\s*shots?|looks?)\b|визуал\w*|внешн\w*\s+вид\w*|выгляд\w*|скриншот\w*|вьюпорт\w*", clause)
        if inspect and appearance:
            return True
    return False


def visual_evidence(task: str, events: list) -> dict:
    """Summarize only reviews linked to the latest successful native capture.

    Missing evidence never proves a visual match. A recorded negative verdict blocks completion until a later positive review.
    """
    required = requires_visual_review(task)
    result = {'required': required, 'status': 'not_run',
              'reason': 'Visual review has not run.' if required else 'Visual review was not requested.'}
    if not required and not any(e.get("kind") in {"viewport_vlm_review", "visual_review_policy"}
                                for e in events or [] if isinstance(e, dict)):
        return result
    capture = None
    for event in events or []:
        if not isinstance(event, dict):
            continue
        if event.get('kind') == 'visual_review_policy':
            policy = event.get('policy') or {}
            if policy.get('requested'):
                required = required or policy.get('required') is True
                if policy.get('status') == 'unavailable':
                    result = {'required': required, 'status': 'unavailable',
                              'reason': policy.get('reason') or 'Automatic review unavailable.'}
            continue
        if event.get('kind') == 'unreal_response':
            response = event.get('result')
            if not isinstance(response, dict) or response.get('dry_run'):
                continue
            if response.get('commands') and all(isinstance(c, dict) and c.get('action') in {
                    'project.save', 'asset.save'} for c in response['commands']):
                continue
            native_capture = response.get('viewport_capture')
            if native_capture is not None:
                capture = native_capture if response.get('success') is True and isinstance(native_capture, dict) else None
                result = {'required': required, 'status': 'unavailable',
                          'reason': 'The latest viewport capture has no completed visual review.'}
                if capture and isinstance(capture.get('image_path'), str) and capture['image_path'].strip():
                    result['image_path'] = capture['image_path']
            elif any(isinstance(c, dict) and c.get('success') and not c.get('skipped') and c.get('changed_objects')
                     for c in response.get('commands', [])) or response.get('changed_objects'):
                capture = None
                result = {'required': required, 'status': 'unavailable',
                          'reason': 'Scene changes have no subsequent viewport review.'}
        elif event.get('kind') == 'viewport_vlm_review':
            reviewed_capture = event.get('viewport_capture')
            path = capture.get('image_path') if capture else None
            if not path or not isinstance(reviewed_capture, dict) or reviewed_capture.get('image_path') != path:
                result = {'required': required, 'status': 'unavailable',
                          'reason': 'Visual review is not linked to the latest native viewport capture.'}
                continue
            review = event.get('review')
            review = review if isinstance(review, dict) else {}
            reason = review.get('reason')
            verdict = review.get('verdict')
            valid_reason = isinstance(reason, str) and bool(reason.strip())
            status = ('passed' if verdict == 'matches' else 'failed' if verdict in {'needs_adjustment', 'incomplete', 'failed'}
                      else 'unavailable') if valid_reason else 'unavailable'
            # A concrete negative visual result must be reconciled, including
            # an automatic review. Missing automatic evidence stays optional.
            required = required or status == 'failed'
            result = {'required': required, 'status': status, 'image_path': path,
                      'reason': reason.strip() if valid_reason else 'Visual review returned no valid verdict and reason.'}
    return result

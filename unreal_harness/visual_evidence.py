"""Explicit visual-review intent and auditable viewport evidence."""
from __future__ import annotations

import re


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
    if not required and not any(e.get("kind") == "viewport_vlm_review" and
                                (e.get("review") or {}).get("verdict") in {"needs_adjustment", "incomplete", "failed"}
                                for e in events or [] if isinstance(e, dict)):
        return result
    capture = None
    for event in events or []:
        if not isinstance(event, dict):
            continue
        if event.get('kind') == 'unreal_response':
            response = event.get('result')
            if not isinstance(response, dict) or response.get('dry_run'):
                continue
            native_capture = response.get('viewport_capture')
            if native_capture is not None:
                capture = native_capture if response.get('success') is True and isinstance(native_capture, dict) else None
                result = {'required': True, 'status': 'unavailable',
                          'reason': 'The latest viewport capture has no completed visual review.'}
                if capture and isinstance(capture.get('image_path'), str) and capture['image_path'].strip():
                    result['image_path'] = capture['image_path']
            elif any(isinstance(c, dict) and c.get('success') and not c.get('skipped') and c.get('changed_objects')
                     for c in response.get('commands', [])) or response.get('changed_objects'):
                capture = None
                result = {'required': True, 'status': 'unavailable',
                          'reason': 'Scene changes have no subsequent viewport review.'}
        elif event.get('kind') == 'viewport_vlm_review':
            reviewed_capture = event.get('viewport_capture')
            path = capture.get('image_path') if capture else None
            if not path or not isinstance(reviewed_capture, dict) or reviewed_capture.get('image_path') != path:
                result = {'required': True, 'status': 'unavailable',
                          'reason': 'Visual review is not linked to the latest native viewport capture.'}
                continue
            review = event.get('review')
            review = review if isinstance(review, dict) else {}
            reason = review.get('reason')
            verdict = review.get('verdict')
            valid_reason = isinstance(reason, str) and bool(reason.strip())
            status = ('passed' if verdict == 'matches' else 'failed' if verdict in {'needs_adjustment', 'incomplete', 'failed'}
                      else 'unavailable') if valid_reason else 'unavailable'
            result = {'required': True, 'status': status, 'image_path': path,
                      'reason': reason.strip() if valid_reason else 'Visual review returned no valid verdict and reason.'}
    return result

"""Keep generated source restrictions grounded in the original request.

Project destinations and reusable source assets have different scopes. This
validator catches explicit restrictions introduced by decomposition, before a
stage becomes an independent task. It never rewrites the user's instruction.
"""
import re


def _clauses(text):
    return re.split(r'[.!?;\n]+(?=\s|$)', text.casefold())


def _restrictions(text):
    found = set()
    for clause in _clauses(text):
        # A destination rule for newly created assets is always legitimate.
        # It says nothing about which existing meshes may be referenced.
        sources = re.search(r'\b(?:existing|source|reuse|use|исходн\w*|существующ\w*|использ\w*)\b', clause)
        only = re.search(r'(?:\bonly\b|\bexclusively\b|только|исключительно)[^,;]*?/game\b', clause)
        new_only = re.search(r'\b(?:new|нов\w*)\s+(?:assets?|ассет\w*|ресурс\w*)\b', clause)
        if sources and only and not new_only and ',' not in clause[sources.end():only.start()]:
            found.add('project_sources_only')
        if re.search(
                r'(?:(?:do not|never|cannot|must not)\s+(?:use|reference|reuse)|'
                r'не\s+(?:использ\w*|ссыла\w*)|запре\w*\s+использ\w*)'
                r'[^,;]*?/engine(?:/basicshapes)?/?(?=\s|$|[,;])', clause):
            found.add('engine_sources_forbidden')
        if ('/game' in clause and re.search(r'cube|primitive|куб|примитив', clause)
                and re.search(r'must\s+(?:copy|duplicate)|(?:обязатель\w*|сначала)\s+(?:скопир\w*|дублир\w*)', clause)):
            found.add('copy_primitives_required')
    return found


def permits_builtin_geometry(request):
    """Evaluate the original request, never a generated stage's extra constraints."""
    return not _restrictions(request).intersection({'project_sources_only', 'engine_sources_forbidden',
                                                   'copy_primitives_required'})


def ungrounded_sources(request, title):
    return _restrictions(title) - _restrictions(request)


def validate_plan_scope(request, tasks):
    """Reject explicit source restrictions absent from the user's request.

    This supplements model decomposition. It does not infer general semantic
    equivalence or authorize a write to an engine package.
    """
    for index, item in enumerate(tasks):
        invented = ungrounded_sources(request, item['title'])
        if invented:
            raise ValueError(
                'Task %d introduces asset source restrictions absent from the original request (%s). '
                'Keep requested output destinations. Existing read-only sources may be referenced '
                'unless the user restricted them. Remove the invented restriction from the title.'
                % (index + 1, ', '.join(sorted(invented))))

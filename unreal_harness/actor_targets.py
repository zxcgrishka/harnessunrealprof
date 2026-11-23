"""Ground explicit, single-actor constraints without guessing missing values."""
import json
import math
import re


_LABEL = re.compile(r'\b(?:actor_label|(?:exact\s+)?label|(?:точн\w+\s+)?метк(?:а|ой|у|е))\s*[:=]?\s*'
                    r'(?:["«\x60]([^"»\x60\n]+)["»\x60]|([\w-]+)(?=\s|[.,;!?]|$))', re.I)
_VECTORS = {"location": r"location|position|положени[еяи]|положением|позици[яию]|позицией|координат\w*",
            "rotation": r"rotation|поворот(?:ом)?|вращени[ея]|вращением",
            "scale": r"scale|масштаб(?:ом)?"}


def actor_target(task):
    if not re.search(r"\b(?:actors?|актор\w*|level\.\w+|actor_label)\b", task, re.I):
        return {}
    labels = {a or b for a, b in _LABEL.findall(task)}
    if len(labels) != 1 or re.search(r"\b(?:two|several|два|несколько|[2-9])\s+(?:actors|актор\w*)\b", task, re.I):
        return {}
    label = labels.pop()
    if label.casefold() in {"of", "is", "the", "для", "актора", "в", "это"}:
        return {}
    expected = {"label": label}
    tags = re.findall(r'\b(?:with\s+(?:the\s+)?tag|тегом|тэгом)\s*[:=]?\s*["«\x60]?([\w-]+)', task, re.I)
    if len(tags) == 1:
        expected["tags"] = tags
    meshes = re.findall(r'/Engine/BasicShapes/[\w]+(?:\.[\w]+)?', task)
    if len(meshes) == 1:
        expected["static_mesh"] = meshes[0]
    for key, names in _VECTORS.items():
        matches = re.findall(r"\b(?:" + names + r")\b\s*(?:[=:]|is|to|в|на)?\s*(\[[^]\n]+\])", task, re.I)
        if len(matches) != 1:
            continue
        try:
            value = json.loads(matches[0])
            if len(value) == 3 and all(type(n) in (float, int) and math.isfinite(n) for n in value):
                expected[key] = value
        except (ValueError, OverflowError):
            continue
    return expected


def actor_coverage_errors(task, criteria):
    expected = actor_target(task)
    if len(expected) < 2:
        return []
    for check in criteria:
        if not isinstance(check, dict) or not isinstance(check.get("command"), dict):
            continue
        if check["command"].get("action") != "level.inspect" or check.get("path") != "actors":
            continue
        items = [check.get("value")] if check.get("operator") == "contains" else check.get("value", [])
        if isinstance(items, list) and any(isinstance(item, dict) and all(item.get(k) == v for k, v in expected.items())
                                           for item in items):
            return []
    return ["Use level.inspect with path=actors, operator=contains and the exact label and properties together: "
            + json.dumps(expected, ensure_ascii=False)]


def editor_only_request(task):
    """Recognize concrete editor deliverables incorrectly routed to a Play session."""
    prose = re.sub(r"/(?:Game|Engine|Script)/[^\s,;]+", " ", task)
    if re.search(r"\b(?:play|pie|gameplay|game|runtime|playable|input|overlap|trigger|event|when|player|"
                 r"игр\w*|геймпле\w*|управлен\w*|событи\w*|при|когда|нажат\w*|триггер\w*|ввод\w*)\b", prose, re.I):
        return False
    return bool(actor_target(task) or re.search(r"\b(?:blueprint|блюпринт\w*)\s+BP_\w+", task, re.I))

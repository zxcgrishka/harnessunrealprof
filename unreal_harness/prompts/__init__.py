"""Versioned system instructions loaded from package resources."""
from functools import lru_cache
from importlib.resources import files
import re


_NAME = re.compile(r"[a-z][a-z0-9_-]*\Z")
_SECTION = re.compile(r"^## ([a-z0-9-]+)\n<!-- spacing (\d+) (\d+) ([01]) -->\n", re.M)
_PARAMETER = re.compile(r"<<([a-z][a-z0-9_]*)>>")


@lru_cache(maxsize=32)
def _fragments(name):
    if not _NAME.fullmatch(name):
        raise ValueError(f"Invalid prompt resource name {name!r}")
    document = files(__package__).joinpath(f"{name}.md").read_text(encoding="utf-8")
    headers = list(_SECTION.finditer(document))
    if not headers or headers[0].start():
        raise ValueError(f"Malformed prompt resource {name!r}")
    sections = {}
    for index, header in enumerate(headers):
        key, leading, trailing, newline = header.groups()
        end = headers[index + 1].start() if index + 1 < len(headers) else len(document)
        if key in sections:
            raise ValueError(f"Duplicate prompt section {name}.{key}")
        body = document[header.end():end].rstrip("\n")
        sections[key] = " " * int(leading) + body + "\n" * int(newline) + " " * int(trailing)
    return sections


def prompt(name, section="system", **values):
    """Load a fixed section and substitute only its declared placeholders."""
    fragment = _fragments(name)[section]
    required = set(_PARAMETER.findall(fragment))
    if required != values.keys():
        raise ValueError(f"Prompt {name}.{section} requires {sorted(required)}")
    return _PARAMETER.sub(lambda match: str(values[match[1]]), fragment)

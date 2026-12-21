"""Declarative skill metadata."""
from dataclasses import dataclass
from pathlib import Path

NAME = r'[a-z][a-z0-9_-]{0,63}'
LISTS = {'tools', 'dependencies', 'keywords', 'references'}


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    path: Path
    keywords: tuple
    tools: tuple
    dependencies: tuple
    references: tuple = ()

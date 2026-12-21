"""Canonical identity for JSON records, independent of their producer."""
import hashlib
import json


def signature(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                    separators=(',', ':'), allow_nan=True).encode('utf-8')).hexdigest()

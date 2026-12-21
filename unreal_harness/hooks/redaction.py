"""Secret redaction for payloads crossing a hook process boundary."""
from ..observability import redact

def sanitize(payload):
    return redact(payload)

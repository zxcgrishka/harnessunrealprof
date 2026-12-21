"""Secret redaction for payloads crossing a hook process boundary."""
from ..diagnostics.observability import redact

def sanitize(payload):
    return redact(payload)

"""
Size limits for intake content that is stored and later embedded in model prompts.
"""

import json

# Measured as json.dumps(..., indent=2) UTF-8 bytes: the form question
# generation and summarization embed in the model request.
MAX_INTAKE_DOCUMENT_BYTES = 64 * 1024
MAX_INTAKE_DOCUMENT_DEPTH = 32

# Raw request ceiling for the routes that accept intake content. Leaves room
# for client whitespace and the surrounding request fields; the parsed values
# are still held to MAX_INTAKE_DOCUMENT_BYTES.
MAX_INTAKE_REQUEST_BODY_BYTES = 2 * MAX_INTAKE_DOCUMENT_BYTES


def _within_depth(value: object, max_depth: int) -> bool:
    pending: list[tuple[object, int]] = [(value, 1)]
    while pending:
        item, depth = pending.pop()
        if isinstance(item, dict):
            children = item.values()
        elif isinstance(item, list):
            children = item
        else:
            continue
        if depth > max_depth:
            return False
        pending.extend((child, depth + 1) for child in children)
    return True


def within_serialized_limit(
    value: object,
    max_bytes: int = MAX_INTAKE_DOCUMENT_BYTES,
    max_depth: int = MAX_INTAKE_DOCUMENT_DEPTH,
) -> bool:
    "True when json.dumps(value, indent=2) fits in max_bytes, computed without building it"

    # The indented encoder recurses, so bound nesting before encoding.
    if not _within_depth(value, max_depth):
        return False

    total = 0
    for chunk in json.JSONEncoder(indent=2).iterencode(value):
        total += len(chunk.encode("utf-8"))
        if total > max_bytes:
            return False
    return True

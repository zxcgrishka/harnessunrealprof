"""Pure evaluation for fresh and reopened results."""
from typing import Dict, Any

def evaluate_assertions(assertions: list[Dict[str, Any]], verified: Dict[str, Any]) -> list[Dict[str, Any]]:
    import re
    results = []
    command_results = {item.get("id"): item for item in verified.get("commands", []) if isinstance(item, dict)}
    for assertion in assertions:
        value: Any = command_results.get(assertion["command_id"], {}).get("data")
        path = assertion["path"][2:]
        tokens = re.findall(r"(?:^|\.)([A-Za-z_][A-Za-z0-9_]*)|\[([0-9]+)\]", path)
        if not tokens or "".join(("." if index and field else "") + (field or "[" + item + "]")
                                  for index, (field, item) in enumerate(tokens)) != path:
            results.append({"assertion": assertion, "success": False, "actual": None})
            continue
        exists = True
        for field, index in tokens:
            try:
                value = value[field] if field else value[int(index)]
            except (KeyError, IndexError, TypeError):
                exists = False
                break
        operator = assertion["operator"]
        expected = assertion.get("value")
        passed = (exists if operator == "exists" else exists and (value == expected if operator == "equals" else value != expected))
        passed = passed and command_results.get(assertion["command_id"], {}).get("success") is True
        results.append({"assertion": assertion, "success": passed, "actual": value if exists else None})
    return results

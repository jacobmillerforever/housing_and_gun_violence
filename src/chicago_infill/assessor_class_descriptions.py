"""Display-only descriptions for the original, same-year Assessor class codes."""
from functools import lru_cache
import hashlib
import json
from pathlib import Path
import re


@lru_cache(maxsize=1)
def dictionary():
    path = Path(__file__).resolve().parents[2] / "config/assessor_class_descriptions.json"
    content = path.read_bytes()
    value = json.loads(content)
    value["sha256"] = hashlib.sha256(content).hexdigest()
    return value


def describe_class(value):
    """Normalize only documented formatting; never guess a missing or unknown code."""
    code = str(value).strip().upper() if value is not None else ""
    if not code:
        return {"description": "Not recorded"}
    code = re.sub(r"^([1-9])-([0-9]{2}[AB]?)$", r"\1\2", code)
    code = re.sub(r"^([0-9]{3})\.0+$", r"\1", code)
    return dictionary()["entries"].get(code, {"description": "Description unavailable"})


def add_class_descriptions(evidence):
    """Attach context without changing frozen records, class values, or model features."""
    lookup = dictionary()
    result = dict(evidence)
    result["assessor_class_dictionary"] = {
        key: lookup[key] for key in ("version", "source", "scope", "sha256")
    }
    result["source_versions"] = {
        **evidence.get("source_versions", {}), "assessor_class_descriptions": lookup["sha256"]
    }
    result["years"] = []
    for annual in evidence["years"]:
        annual = dict(annual)
        for name in ("universe", "characteristics"):
            annual[name] = [
                {**row, "class_description": describe_class(row.get("class"))["description"],
                 "class_description_note": describe_class(row.get("class")).get("note")}
                for row in annual.get(name, [])
            ]
        result["years"].append(annual)
    return result

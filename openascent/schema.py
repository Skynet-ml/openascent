"""The JSON Schema of ``ascent.toml``, for editors and other tools.

The schema holds the sections, the keys and the type of each value. It cannot
hold the rules across sections, such as "a [metric] needs a [run] or a stage",
or the rules on the files that the contract names. :func:`openascent.contract.parse_constraints`
and ``ascent check`` are the full check.
"""

from __future__ import annotations

import json
from typing import Any

from .contract import (
    _CONTROL_CHARS,
    _IMAGE,
    _MAX_COMMAND_CHARS,
    _MAX_COMMAND_PARTS,
    _MAX_HOSTS,
    _MAX_IMAGE_NAME,
    _MAX_NAMES,
    _MAX_PATHS,
    _MAX_TABLES,
    _MAX_VCPUS,
    DIRECTIONS,
)

_ID = "https://raw.githubusercontent.com/Skynet-ml/openascent/main/ascent.schema.json"
_TABLE_NAME = "^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$"
_PATH = {"type": "string", "description": "A path inside the repository."}
_PATHS = {"type": "array", "items": _PATH, "maxItems": _MAX_PATHS}
# The parser refuses a control character in any command part, so the schema can too.
_NO_CONTROL_CHARS = f"^[^{_CONTROL_CHARS.pattern[1:-1]}]*$"
_COMMAND = {
    "type": "array",
    "items": {
        "type": "string",
        "minLength": 1,
        "maxLength": _MAX_COMMAND_CHARS,
        "pattern": _NO_CONTROL_CHARS,
    },
    "minItems": 1,
    "maxItems": _MAX_COMMAND_PARTS,
}
_ENTRY = {
    "description": '"path/to/file.py:function", or a command list such as ["node", "run.js"].',
    "anyOf": [{"type": "string", "pattern": r"\.py:[^:]+$"}, _COMMAND],
}
_TIMEOUT = {"type": "number", "exclusiveMinimum": 0, "description": "Seconds."}
_VCPUS = {
    "type": "integer",
    "minimum": 1,
    "maximum": _MAX_VCPUS,
    "anyOf": [{"const": 1}, {"multipleOf": 2}],
    "description": f"1, or an even number from 2 to {_MAX_VCPUS} with the default runner limits.",
}
# [run] and [metric] name their box image in one of two ways, never both (SKY-887).
_BOX = {
    "image": {
        "type": "string",
        # A JSON Schema pattern is a search, and "$" would also match before a final newline.
        "pattern": f"^{_IMAGE.pattern}$(?![\\s\\S])",
        # The name, then "@sha256:" and 64 hex characters.
        "maxLength": _MAX_IMAGE_NAME + len("@sha256:") + 64,
        "description": "The box image, pinned by its digest: name@sha256:<64 lowercase hex>.",
    },
    "dockerfile": {
        **_PATH,
        "description": "The path of a Dockerfile; its folder is the build context.",
    },
}
_ROLE = {
    "mcp": {**_PATH, "description": "The path of the role's .mcp.json file."},
    "network": {
        "type": "array",
        "items": {"type": "string", "maxLength": 253},
        "maxItems": _MAX_HOSTS,
        "description": "The public host names the role can reach; [] for no network.",
    },
    "services": {
        "type": "array",
        "items": {"type": "string"},
        "maxItems": _MAX_NAMES,
        "description": "Names of [services.<name>] tables.",
    },
    "illegal": {**_PATH, "description": "The path of a markdown file of rules."},
}
_SCORES = {
    "type": "object",
    "propertyNames": {"minLength": 1},
    "maxProperties": _MAX_NAMES,
}
_KEYS: dict[str, dict[str, Any]] = {
    "paths": {"editable": {**_PATHS, "minItems": 1}, "protected": _PATHS},
    "setup": {"command": {"type": "string"}},
    "proposer": {**_ROLE, "entry": _COMMAND, "setup": _COMMAND},
    "optimizer": {
        "entry": {
            **_COMMAND,
            "description": "The optimizer command, such as"
            ' ["python", "optimizer.py"]. It calls the edit, run and eval steps.',
        }
    },
    "metric": {
        **_ROLE,
        "files": _PATHS,
        "exploits": _PATH,
        "reference": _PATH,
        "entry": _ENTRY,
        "direction": {"enum": list(DIRECTIONS)},
        "setup": {"type": "string"},
        "vcpus": _VCPUS,
        "scores": {**_SCORES, "additionalProperties": {"enum": list(DIRECTIONS)}},
        **_BOX,
    },
    "run": {**_ROLE, "entry": _ENTRY, "timeout": _TIMEOUT, "vcpus": _VCPUS, **_BOX},
    "data": {"cases": {**_PATH, "description": "The path of a JSONL file of cases."}},
    "sandbox": {"compose": {**_PATH, "description": "The path of a Compose file."}},
    "outcome": {
        "target": {"type": "number"},
        "require": {**_SCORES, "additionalProperties": {"type": "number"}},
    },
}
_REQUIRED = {"run": ["entry"], "data": ["cases"]}
_HEADERS = {"type": "object", "additionalProperties": {"type": "string"}}
# A secret in a url reaches logs, so a query value never holds ${NAME} (SKY-999).
_QUERY = {
    "type": "object",
    "description": 'Plain url query values, such as { format = "json" }. A secret goes in headers.',
    "additionalProperties": {"type": "string", "not": {"pattern": "\\$\\{"}},
}


# The optimizer steps (SKY-1294). Each step call is a stage call: the body is
# {"input": {"call_id", "items"}} and the answer {"output": {"items"}}, one result
# for each item. Items and results are open objects, so a runner can add keys.
_ID_TEXT = {"type": "string", "minLength": 1}
_CANDIDATE = {**_ID_TEXT, "description": "A candidate id that the runner gave."}
_INDEX = {"type": "integer", "minimum": 0}
_ITEM_ERROR = {
    "type": "object",
    "required": ["error"],
    "properties": {"error": {"type": "string", "description": "Why this item failed."}},
    "description": "The result of an item that failed. The other items still have results.",
}
_METRIC_ANSWER = {
    "type": "object",
    "required": ["score"],
    "properties": {
        "score": {"type": "number"},
        "feedback": {"type": "string"},
        "scores": {
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "required": ["score"],
                "properties": {"score": {"type": "number"}, "feedback": {"type": "string"}},
            },
        },
    },
}


def _step_items() -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    """Build the item and result schema of each optimizer step.

    The import is here, not at the top: ``python -m openascent.optimize`` must
    run that module once, so the package does not load it at import time.

    Returns:
        The item schema and the result schema, by step name.
    """
    from .optimize import HISTORY_STEPS, MEMORY_OPS

    history_step = {"enum": list(HISTORY_STEPS)}
    return {
        "edit": (
            {
                "type": "object",
                "required": ["parents"],
                "properties": {
                    "parents": {"type": "array", "items": _CANDIDATE, "minItems": 1},
                    "instruction": {"type": "string", "description": "Text for the Proposer."},
                    "context": {"description": "Any JSON value for the Proposer."},
                },
            },
            {
                "type": "object",
                "required": ["candidate"],
                "properties": {"candidate": _CANDIDATE, "summary": {"type": "string"}},
            },
        ),
        "run": (
            {
                "type": "object",
                "required": ["candidate", "case"],
                "properties": {
                    "candidate": _CANDIDATE,
                    "case": {**_INDEX, "description": "The index of a case of the run."},
                },
            },
            {
                "type": "object",
                "required": ["run", "output"],
                "properties": {
                    "run": {**_ID_TEXT, "description": "The id of this run, for eval."},
                    "output": {"description": "The candidate's output, any JSON value."},
                    "elapsed_s": {"type": "number", "minimum": 0},
                },
            },
        ),
        "eval": (
            {"type": "object", "required": ["run"], "properties": {"run": _ID_TEXT}},
            {**_METRIC_ANSWER, "description": "The metric answer object."},
        ),
        "history": (
            {
                "type": "object",
                "properties": {
                    "scope": {"enum": ["run", "repository"], "default": "run"},
                    "after": {**_INDEX, "default": 0},
                    "limit": {**_INDEX, "default": 100},
                    "steps": {"type": "array", "items": history_step},
                },
            },
            {
                "type": "object",
                "required": ["events", "next"],
                "properties": {
                    "events": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "required": ["index", "run_id", "step", "call_id", "item", "result"],
                            "properties": {
                                "index": _INDEX,
                                "run_id": _ID_TEXT,
                                "step": history_step,
                                "call_id": _ID_TEXT,
                                "item": {"type": "object"},
                                "result": {"type": "object"},
                            },
                        },
                    },
                    "next": {**_INDEX, "description": "The after value of the next page."},
                },
            },
        ),
        "memory": (
            {
                "type": "object",
                "required": ["op"],
                "properties": {
                    "op": {"enum": list(MEMORY_OPS)},
                    "key": {"type": "string", "minLength": 1},
                    "value": {"description": "Any JSON value, for set."},
                    "prefix": {"type": "string", "description": "For list."},
                },
                "allOf": [
                    {
                        "if": {"properties": {"op": {"enum": ["get", "set", "delete"]}}},
                        "then": {"required": ["key"]},
                    },
                    {
                        "if": {"properties": {"op": {"const": "set"}}},
                        "then": {"required": ["value"]},
                    },
                ],
            },
            {
                "type": "object",
                "description": "get: found and value. list: keys. set and delete: {}.",
                "properties": {
                    "found": {"type": "boolean"},
                    "value": {},
                    "keys": {"type": "array", "items": {"type": "string"}},
                },
            },
        ),
        "log": (
            {
                "type": "object",
                "required": ["event"],
                "properties": {
                    "event": {"type": "string", "minLength": 1},
                    "fields": {"type": "object"},
                },
            },
            {"type": "object"},
        ),
    }


def _optimizer_defs() -> dict[str, Any]:
    """Build the ``$defs`` of the optimizer protocol.

    Returns:
        For each step, ``optimizer_<step>_request`` and ``optimizer_<step>_answer``,
        and the optimizer's own input and output files.
    """
    from .optimize import MAX_CALL_ID_CHARS, MAX_ITEMS

    defs: dict[str, Any] = {
        "optimizer_input": {
            "description": "The optimizer's input file: a run call input.",
            "type": "object",
            "required": ["input"],
            "additionalProperties": False,
            "properties": {
                "input": {
                    "type": "object",
                    "required": ["baseline", "cases"],
                    "properties": {
                        "baseline": _CANDIDATE,
                        "cases": {**_INDEX, "description": "How many cases the run has."},
                        "budget": {"type": "object", "description": "Limits, such as edits."},
                        "direction": {"enum": list(DIRECTIONS)},
                    },
                }
            },
        },
        "optimizer_output": {
            "description": "The optimizer's output file: a run call output.",
            "type": "object",
            "required": ["output"],
            "additionalProperties": False,
            "properties": {
                "output": {
                    "type": "object",
                    "required": ["best"],
                    "properties": {"best": {"anyOf": [_CANDIDATE, {"type": "null"}]}},
                }
            },
        },
    }
    for step, (item, result) in _step_items().items():
        defs[f"optimizer_{step}_request"] = {
            "description": f"The body of a POST to ASCENT_STAGE_{step.upper()}_URL.",
            "type": "object",
            "required": ["input"],
            "additionalProperties": False,
            "properties": {
                "input": {
                    "type": "object",
                    "required": ["call_id", "items"],
                    "properties": {
                        "call_id": {
                            **_ID_TEXT,
                            "maxLength": MAX_CALL_ID_CHARS,
                            "description": "The stable id of the call. The same id gets the"
                            " same answer, from the runner's step log.",
                        },
                        "items": {"type": "array", "items": item, "maxItems": MAX_ITEMS},
                    },
                }
            },
        }
        defs[f"optimizer_{step}_answer"] = {
            "description": f"The body of a 2xx answer of the {step} step.",
            "type": "object",
            "required": ["output"],
            "properties": {
                "output": {
                    "type": "object",
                    "required": ["items"],
                    "properties": {
                        "items": {
                            "type": "array",
                            "description": "One result for each item, in item order.",
                            "items": {"anyOf": [_ITEM_ERROR, result]},
                        }
                    },
                }
            },
        }
    return defs


def _table(keys: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    """Build the schema of one table that accepts only the given keys.

    Args:
        keys: The schema of each key.
        required: The keys the table must have.

    Returns:
        The table's schema.
    """
    table: dict[str, Any] = {"type": "object", "additionalProperties": False, "properties": keys}
    if required:
        table["required"] = required
    return table


def _named(table: dict[str, Any]) -> dict[str, Any]:
    """Build the schema of a section that holds one table for each name.

    Args:
        table: The schema of each named table.

    Returns:
        The section's schema.
    """
    return {
        "type": "object",
        "propertyNames": {"pattern": _TABLE_NAME},
        "maxProperties": _MAX_TABLES,
        "additionalProperties": table,
    }


def contract_schema() -> dict[str, Any]:
    """Build the JSON Schema of ``ascent.toml``, read as TOML into JSON.

    Returns:
        The schema, draft 2020-12.
    """
    sections = {name: _table(keys, _REQUIRED.get(name)) for name, keys in _KEYS.items()}
    for name in ("run", "metric"):
        sections[name]["not"] = {"required": ["image", "dockerfile"]}
    target = {**_ROLE, "entry": _ENTRY, "vcpus": _VCPUS, "timeout": _TIMEOUT}
    service = {"url": {"type": "string"}, "headers": _HEADERS, "query": _QUERY}
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": _ID,
        "title": "OpenAscent contract (ascent.toml), version 1",
        "description": (
            "The sections, keys and value types of ascent.toml. The schema cannot hold the"
            " rules across sections, such as 'a [metric] needs a [run] or a stage', or the"
            " rules on the files the contract names. ascent check is the full check."
        ),
        "type": "object",
        "additionalProperties": False,
        "required": ["version"],
        "properties": {
            "version": {"type": "integer", "const": 1},
            "instructions": {**_PATH, "description": "The path of the instructions file."},
            "tool": {
                "type": "object",
                "additionalProperties": {"type": "object"},
                "description": "[tool.<name>] tables hold data that the parser does not read.",
            },
            **sections,
            "target": _named(_table(target, ["entry"])),
            "services": _named(_table(service, ["url"])),
        },
        "$defs": _optimizer_defs(),
    }


def schema_text() -> str:
    """Return the schema as the text of ``ascent.schema.json``.

    Returns:
        Indented JSON with a final newline.
    """
    return json.dumps(contract_schema(), indent=2) + "\n"

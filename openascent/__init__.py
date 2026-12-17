"""OpenAscent: the reference Python package of the OpenAscent standard.

A component reads the JSON file that ``ASCENT_INPUT`` names, writes the JSON
file that ``ASCENT_OUTPUT`` names, and exits 0. This package implements the
runner side of that rule, and reads the ``ascent.toml`` contract.

An optimizer is a component too: :mod:`openascent.optimize` is the SDK of its
edit, run and eval steps.
"""

from .component import (
    MAX_OUTPUT_BYTES,
    FunctionEntry,
    MetricCall,
    RunCall,
    call_metric,
    call_run,
    parse_entry,
)
from .contract import (
    CONSTRAINTS_FILE,
    ConstraintsError,
    RepoConstraints,
    RunnerLimits,
    parse_constraints,
    read_constraints,
)
from .helpers import HelperError, StageError, call, llm, log
from .result import (
    AscentError,
    ExitCodeError,
    InvalidFormError,
    InvalidJsonError,
    MetricResult,
    NamedScore,
    NoOutputError,
    OutputFileError,
    StartError,
    TimeLimitError,
    check_metric_result,
    check_run_output,
    load_json,
)
from .schema import contract_schema

__version__ = "0.5.0"

# The optimizer SDK loads on first use, so that ``python -m openascent.optimize``
# runs the module once, as ``__main__``.
_OPTIMIZE_NAMES = frozenset({"LocalRunner", "OptimizeError", "Sdk", "run_optimizer"})


def __getattr__(name: str) -> object:
    """Load a name of the optimizer SDK on first use.

    Args:
        name: The attribute name.

    Returns:
        The attribute of :mod:`openascent.optimize`.

    Raises:
        AttributeError: The package has no such attribute.
    """
    if name in _OPTIMIZE_NAMES:
        from . import optimize

        return getattr(optimize, name)
    raise AttributeError(f"module 'openascent' has no attribute {name!r}")


__all__ = [
    "CONSTRAINTS_FILE",
    "MAX_OUTPUT_BYTES",
    "AscentError",
    "ConstraintsError",
    "ExitCodeError",
    "FunctionEntry",
    "HelperError",
    "InvalidFormError",
    "InvalidJsonError",
    "LocalRunner",
    "MetricCall",
    "MetricResult",
    "NamedScore",
    "NoOutputError",
    "OptimizeError",
    "OutputFileError",
    "RepoConstraints",
    "RunCall",
    "RunnerLimits",
    "Sdk",
    "StageError",
    "StartError",
    "TimeLimitError",
    "__version__",
    "call",
    "call_metric",
    "call_run",
    "check_metric_result",
    "check_run_output",
    "contract_schema",
    "llm",
    "load_json",
    "log",
    "parse_constraints",
    "parse_entry",
    "read_constraints",
    "run_optimizer",
]

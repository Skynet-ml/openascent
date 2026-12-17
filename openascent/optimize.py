"""The optimizer SDK: an optimizer calls edit, run and eval over HTTP.

An optimizer is a component in any language. The runner starts it as a run
call (the two-file rule), and gives it six step URLs in environment variables
of the stage form, ``ASCENT_STAGE_<STEP>_URL``:

- ``edit``: the Proposer makes one candidate for each item.
- ``run``: a candidate runs on one case for each item.
- ``eval``: the metric scores one run for each item.
- ``history``: the events of this run, or of every run on the repository.
- ``memory``: a key-value store that lasts across runs on the repository.
- ``log``: log events.

Each step is one POST in the stage call form: the body is
``{"input": {"call_id": <text>, "items": [<item>, ...]}}`` and a success answer
is ``{"output": {"items": [<result>, ...]}}``, one result for each item, in
item order. The runner may work on the items in parallel.

Recovery: the ``call_id`` names the call. A runner keeps a step log and answers
a ``call_id`` that it already finished from the log, without doing the work
again. :class:`Sdk` makes each ``call_id`` from the call's place in the program
and a digest of its items, so a program that restarts sends the same ids for
its finished calls and gets the same answers.

This module uses only the standard library. :class:`LocalRunner` is a small
runner for tests and for trying an optimizer on a toy task::

    python -m openascent.optimize -- python optimizer.py
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import random
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .component import _input_bytes, call_run
from .helpers import MAX_ANSWER_BYTES, HelperError, _load, _post
from .result import AscentError, InvalidJsonError, load_json

STEPS = ("edit", "run", "eval", "history", "memory", "log")
# The steps whose items and results are the run's history: what was tried and how it scored.
HISTORY_STEPS = ("edit", "run", "eval")
MAX_CALL_ID_CHARS = 200
MAX_ITEMS = 10_000
MEMORY_OPS = ("get", "set", "delete", "list")


class OptimizeError(HelperError):
    """A step call failed as a whole: the step is absent, the runner failed, or the answer is bad.

    One item that fails does not raise: its result is ``{"error": "<text>"}``.
    """


def step_variable(step: str) -> str:
    """Return the environment variable that holds the URL of a step.

    Args:
        step: One of :data:`STEPS`.

    Returns:
        ``ASCENT_STAGE_<STEP>_URL``, for example ``ASCENT_STAGE_EDIT_URL``.
    """
    return f"ASCENT_STAGE_{step.upper()}_URL"


def call_id(seq: int, step: str, items: Sequence[object], previous: str = "") -> str:
    """Make the stable id of one step call.

    Args:
        seq: The place of the call in the program: 1 for the first call, 2 for the next.
        step: The step name.
        items: The items of the call.
        previous: The id of the program's call before this one; empty for the first call.

    Returns:
        ``<seq>-<step>-<digest>``, where the digest is 16 hex characters of the
        SHA-256 of the previous id, the step and the items as canonical JSON.
        The same program gives the same ids. The ids chain: when one call
        changes, it and every call after it get new ids, so a runner never
        answers them from the old path of the program.
    """
    canonical = json.dumps(
        [previous, step, items],
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"{seq}-{step}-{digest}"


class Sdk:
    """The steps an optimizer calls: edit, run, eval, history, memory and log.

    Each method takes a list of items and returns a list of results, one for
    each item, in item order. A result is a JSON object. An item that failed
    has the result ``{"error": "<text>"}``; the method does not raise for it.

    Make the calls in a fixed order. The call ids count the calls, so a program
    that calls in another order after a restart gets new ids and does the work
    again. Put parallel work in one call with many items, not in many threads.
    """

    def __init__(
        self,
        input: object = None,
        *,
        urls: Mapping[str, str] | None = None,
        retries: int = 5,
        backoff_s: float = 0.5,
    ) -> None:
        """Make the SDK of one optimizer program.

        Args:
            input: The optimizer's input, the ``input`` value of its input file.
            urls: The URL of each step by step name. ``None`` reads the
                ``ASCENT_STAGE_<STEP>_URL`` variables.
            retries: How many times to send a call again when the runner cannot
                be reached or gives the status 502, 503 or 504. The call id stays
                the same, so a retry never does the work twice.
            backoff_s: The wait before the first retry. Each next wait doubles, up to 8 s.

        Raises:
            ValueError: ``retries`` is not an integer from 0, or ``backoff_s`` is below 0.
        """
        if isinstance(retries, bool) or not isinstance(retries, int) or retries < 0:
            raise ValueError("retries must be an integer from 0.")
        if not isinstance(backoff_s, int | float) or not backoff_s >= 0:
            raise ValueError("backoff_s must be a number from 0.")
        self.input = input
        if urls is None:
            urls = {step: os.environ.get(step_variable(step), "") for step in STEPS}
        self._urls = {step: urls.get(step, "") for step in STEPS}
        self._retries = retries
        self._backoff_s = float(backoff_s)
        self._seq = 0
        self._last_id = ""
        self._lock = threading.Lock()

    def edit(self, items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Ask the Proposer for one new candidate for each item.

        Args:
            items: ``{"parents": [<candidate id>, ...], "instruction": <text>,
                "context": <any>}``. Only ``parents`` is required.

        Returns:
            ``{"candidate": <new id>, "summary": <text>}`` for each item.
        """
        return self._step("edit", items)

    def run(self, items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Run a candidate on one case for each item.

        Args:
            items: ``{"candidate": <id>, "case": <case index>}``.

        Returns:
            ``{"run": <run id>, "output": <any>, "elapsed_s": <seconds>}`` for each item.
        """
        return self._step("run", items)

    def eval(self, items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Score one run with the metric for each item.

        Args:
            items: ``{"run": <run id>}``.

        Returns:
            The metric answer object for each item: ``score``, and maybe
            ``feedback`` and ``scores``.
        """
        return self._step("eval", items)

    def history(self, items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Read events of edit, run and eval calls.

        Args:
            items: ``{"scope": "run" | "repository", "after": <index>,
                "limit": <count>, "steps": [<step>, ...]}``. All keys are optional.

        Returns:
            ``{"events": [<event>, ...], "next": <index>}`` for each item.
        """
        return self._step("history", items)

    def memory(self, items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Read and write the memory that lasts across runs on the repository.

        The runner applies the items in order.

        Args:
            items: ``{"op": "get", "key": k}``, ``{"op": "set", "key": k, "value": v}``,
                ``{"op": "delete", "key": k}`` or ``{"op": "list", "prefix": p}``.

        Returns:
            ``{"found": <bool>, "value": <any>}`` for get, ``{"keys": [...]}``
            for list, ``{}`` for set and delete.
        """
        return self._step("memory", items)

    def log(self, items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Send log events. A restarted program does not log its finished calls twice.

        Args:
            items: ``{"event": <name>, "fields": {<name>: <any>, ...}}``.

        Returns:
            ``{}`` for each item.
        """
        return self._step("log", items)

    def _step(self, step: str, items: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Send one step call and check its answer.

        Args:
            step: The step name.
            items: The items.

        Returns:
            One result object for each item.

        Raises:
            ValueError: The items are not a list of JSON objects. No request is sent.
            OptimizeError: The step has no URL, the runner gave an error answer
                (after the retries), or the answer is not valid.
        """
        if not isinstance(items, list | tuple) or not all(isinstance(i, dict) for i in items):
            raise ValueError(f"The {step} items must be a list of dicts.")
        if len(items) > MAX_ITEMS:
            raise ValueError(f"A step call takes at most {MAX_ITEMS} items.")
        items = list(items)
        body = _input_bytes(items, f"The {step} items")
        if not items:
            return []
        url = self._urls[step]
        if not url:
            raise OptimizeError(
                f"The variable {step_variable(step)} is absent or empty. "
                f"The runner gives the optimizer no {step} step."
            )
        with self._lock:
            self._seq += 1
            key = self._last_id = call_id(self._seq, step, items, self._last_id)
        body = _input_bytes({"input": {"call_id": key, "items": items}})
        what = f"The {step} step"
        for attempt in range(self._retries + 1):
            try:
                data = _post(url, body, {}, OptimizeError, what)
                break
            except OptimizeError as error:
                if not error.retryable or attempt == self._retries:
                    raise
                time.sleep(min(self._backoff_s * 2**attempt, 8.0))
        answer = _load(data, OptimizeError, what)
        output = answer.get("output") if isinstance(answer, dict) else None
        results = output.get("items") if isinstance(output, dict) else None
        if not isinstance(results, list):
            raise OptimizeError(
                f'{what} gave an answer that is not {{"output": {{"items": [...]}}}}.'
            )
        if len(results) != len(items) or not all(isinstance(r, dict) for r in results):
            raise OptimizeError(
                f"{what} gave {len(results)} results for {len(items)} items, or a result"
                " that is not an object. It must give one object for each item."
            )
        return results


def run_optimizer(optimize: Callable[[Sdk], object]) -> None:
    """Run an optimizer function as a component, under the two-file rule.

    Read the input file that ``ASCENT_INPUT`` names, call ``optimize(sdk)``,
    and write its return value as ``{"output": <value>}`` to the file that
    ``ASCENT_OUTPUT`` names. The value should be ``{"best": <candidate id>}``.

    Args:
        optimize: The optimizer function. It gets an :class:`Sdk` whose
            ``input`` is the optimizer's input.

    Raises:
        OptimizeError: A variable is absent, or the input file is not
            ``{"input": ...}``.
        ValueError: The return value is not strict JSON.
    """
    paths = {name: os.environ.get(name) for name in ("ASCENT_INPUT", "ASCENT_OUTPUT")}
    missing = [name for name, path in paths.items() if not path]
    if missing:
        raise OptimizeError(f"The variable {missing[0]} is absent or empty.")
    try:
        with open(paths["ASCENT_INPUT"], "rb") as file:
            value = load_json(file.read())
    except (OSError, InvalidJsonError) as error:
        raise OptimizeError(f"The input file cannot be read as JSON: {error}") from None
    if not isinstance(value, dict) or set(value) != {"input"}:
        raise OptimizeError('The input file must hold exactly {"input": ...}.')
    result = optimize(Sdk(value["input"]))
    data = _input_bytes({"output": result}, "The optimizer's return value")
    with open(paths["ASCENT_OUTPUT"], "wb") as file:
        file.write(data)


Handler = Callable[[dict[str, Any]], dict[str, Any]]


class LocalRunner:
    """A small runner of the optimizer steps, in one process, for tests and trials.

    You give it the work of edit, run and eval as one function each; it serves
    all six steps on local URLs. It keeps a step log by call id, so a program
    that restarts gets its finished calls from the log, and ``calls`` counts
    only the calls that did the work.
    """

    def __init__(
        self,
        edit: Handler,
        run: Handler,
        eval: Handler,
        *,
        run_id: str = "local",
        past_events: Sequence[Mapping[str, Any]] = (),
        memory: Mapping[str, Any] | None = None,
        workers: int = 8,
    ) -> None:
        """Make a runner.

        Args:
            edit: Makes the result of one edit item.
            run: Makes the result of one run item.
            eval: Makes the result of one eval item.
            run_id: The id of this run in its history events.
            past_events: Events of past runs on the repository, oldest first.
            memory: The memory that past runs left.
            workers: How many items of one call run at the same time.
        """
        self._work: dict[str, Handler] = {"edit": edit, "run": run, "eval": eval}
        self.run_id = run_id
        self.past_events = [dict(event) for event in past_events]
        self.events: list[dict[str, Any]] = []
        self.memory: dict[str, Any] = dict(memory or {})
        self.logs: list[dict[str, Any]] = []
        # call id -> (step, items, answer): the step log.
        self.step_log: dict[str, tuple[str, list[Any], dict[str, Any]]] = {}
        # The calls that did the work, by step; a call answered from the step log does not count.
        self.calls: dict[str, int] = dict.fromkeys(STEPS, 0)
        # Every request and answer body, in order, for tests.
        self.exchanges: list[tuple[str, object, object]] = []
        self._workers = workers
        self._lock = threading.Lock()
        # call id -> (step, items, done event): the calls that are running now.
        self._pending: dict[str, tuple[str, list[Any], threading.Event]] = {}
        self._server: ThreadingHTTPServer | None = None

    def __enter__(self) -> LocalRunner:
        """Start the server.

        Returns:
            The runner.
        """
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        """Stop the server."""
        self.stop()

    def start(self) -> None:
        """Serve the steps on a free port of 127.0.0.1, in a daemon thread."""
        runner = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - the name http.server calls
                length = int(self.headers.get("Content-Length") or 0)
                step = self.path.strip("/")
                status, answer = runner.handle(step, self.rfile.read(length))
                data = json.dumps(answer).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *_: object) -> None:
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        """Stop the server."""
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def env(self) -> dict[str, str]:
        """Return the step variables for the optimizer command.

        Returns:
            ``ASCENT_STAGE_<STEP>_URL`` for each step.
        """
        if self._server is None:
            raise RuntimeError("The runner is not started.")
        port = self._server.server_address[1]
        return {step_variable(step): f"http://127.0.0.1:{port}/{step}" for step in STEPS}

    def call(
        self, command: Sequence[str], input: object, *, timeout_s: float = 600.0, cwd: str = "."
    ) -> object:
        """Run an optimizer command once against this runner.

        Args:
            command: The command, such as ``["python", "optimizer.py"]``.
            input: The optimizer's input.
            timeout_s: The time limit of the whole optimizer.
            cwd: The working directory of the command.

        Returns:
            The optimizer's output.

        Raises:
            AscentError: The command failed; a subclass names the cause.
        """
        env = {**os.environ, **self.env()}
        return call_run(tuple(command), input, timeout_s=timeout_s, cwd=cwd, env=env).output

    def handle(self, step: str, body: bytes) -> tuple[int, dict[str, Any]]:
        """Answer one step call.

        Args:
            step: The step name, from the URL path.
            body: The request body.

        Returns:
            The status code and the answer body.
        """
        status, answer, request = self._answer(step, body)
        with self._lock:
            self.exchanges.append((step, request, answer))
        return status, answer

    def _answer(self, step: str, body: bytes) -> tuple[int, dict[str, Any], object]:
        if step not in STEPS:
            return 404, {"error": f"There is no step {step!r}."}, None
        try:
            request = load_json(body) if len(body) <= MAX_ANSWER_BYTES else None
        except InvalidJsonError:
            request = None
        inner = request.get("input") if isinstance(request, dict) else None
        if (
            not isinstance(request, dict)
            or set(request) != {"input"}
            or not isinstance(inner, dict)
            or not isinstance(inner.get("call_id"), str)
            or not 1 <= len(inner["call_id"]) <= MAX_CALL_ID_CHARS
            or not isinstance(inner.get("items"), list)
            or not all(isinstance(item, dict) for item in inner["items"])
            or len(inner["items"]) > MAX_ITEMS
        ):
            return (
                400,
                {"error": 'The body must be {"input": {"call_id": <text>, "items": [<object>]}}.'},
                request,
            )
        key, items = inner["call_id"], inner["items"]
        with self._lock:
            done = self.step_log.get(key)
            busy = self._pending.get(key)
            if done is None and busy is None:
                mine = self._pending[key] = (step, items, threading.Event())
        if busy is not None:
            # The same call is still running, for example a retry after a lost
            # connection: wait for its answer, and do not do the work twice.
            busy[2].wait()
            with self._lock:
                done = self.step_log.get(key)
            if done is None:
                return 503, {"error": f"The call {key!r} failed. Send it again."}, request
        if done is not None:
            if done[0] != step or done[1] != items:
                return (
                    409,
                    {"error": f"The call id {key!r} was used for other items or another step."},
                    request,
                )
            return 200, done[2], request
        try:
            if step in self._work:
                work = self._work[step]
                with ThreadPoolExecutor(max_workers=self._workers) as pool:
                    results = list(pool.map(lambda item: _safe(work, item), items))
            else:
                results = [_safe(getattr(self, f"_{step}"), item) for item in items]
            answer = {"output": {"items": results}}
            self._finish(key, step, items, answer)
        finally:
            with self._lock:
                self._pending.pop(key, None)
            mine[2].set()
        return 200, answer, request

    def _finish(self, key: str, step: str, items: list[Any], answer: dict[str, Any]) -> None:
        """Write a finished call to the step log, and its items to the history.

        Args:
            key: The call id.
            step: The step name.
            items: The items.
            answer: The answer body.
        """
        results = answer["output"]["items"]
        with self._lock:
            self.calls[step] += 1
            if step in HISTORY_STEPS:
                for item, result in zip(items, results, strict=True):
                    self.events.append(
                        {
                            "index": len(self.past_events) + len(self.events),
                            "run_id": self.run_id,
                            "step": step,
                            "call_id": key,
                            "item": item,
                            "result": result,
                        }
                    )
            self.step_log[key] = (step, items, answer)

    def _history(self, item: dict[str, Any]) -> dict[str, Any]:
        scope = item.get("scope", "run")
        after = item.get("after", 0)
        limit = item.get("limit", 100)
        steps = item.get("steps", list(HISTORY_STEPS))
        if scope not in ("run", "repository"):
            raise ValueError('scope must be "run" or "repository".')
        for name, value in (("after", after), ("limit", limit)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be an integer from 0.")
        if not isinstance(steps, list) or not set(steps) <= set(HISTORY_STEPS):
            raise ValueError(f"steps must be a list of {', '.join(HISTORY_STEPS)}.")
        with self._lock:
            events = list(self.events)
        if scope == "repository":
            events = self.past_events + events
        chosen = [e for e in events if e["index"] >= after and e["step"] in steps][:limit]
        last = chosen[-1]["index"] + 1 if chosen else after
        return {"events": chosen, "next": last}

    def _memory(self, item: dict[str, Any]) -> dict[str, Any]:
        op = item.get("op")
        if op not in MEMORY_OPS:
            raise ValueError(f"op must be one of {', '.join(MEMORY_OPS)}.")
        if op == "list":
            prefix = item.get("prefix", "")
            if not isinstance(prefix, str):
                raise ValueError("prefix must be a string.")
            with self._lock:
                return {"keys": sorted(k for k in self.memory if k.startswith(prefix))}
        key = item.get("key")
        if not isinstance(key, str) or not key:
            raise ValueError("key must be a non-empty string.")
        with self._lock:
            if op == "get":
                return {"found": key in self.memory, "value": self.memory.get(key)}
            if op == "set":
                if "value" not in item:
                    raise ValueError("set needs a value.")
                self.memory[key] = item["value"]
            else:
                self.memory.pop(key, None)
        return {}

    def _log(self, item: dict[str, Any]) -> dict[str, Any]:
        event, fields = item.get("event"), item.get("fields", {})
        if not isinstance(event, str) or not event or not isinstance(fields, dict):
            raise ValueError("A log item is {'event': <name>, 'fields': {...}}.")
        with self._lock:
            self.logs.append({"event": event, "fields": fields})
        return {}


def _safe(work: Handler, item: dict[str, Any]) -> dict[str, Any]:
    """Do the work of one item, and turn a failure into an error result.

    Args:
        work: The function of the step.
        item: The item.

    Returns:
        The result, or ``{"error": <text>}``.
    """
    try:
        result = work(item)
    except Exception as error:  # noqa: BLE001 - one failed item must not fail the call
        return {"error": f"{type(error).__name__}: {error}"}
    if not isinstance(result, dict):
        return {"error": "The step gave a result that is not an object."}
    return result


TOY_CASES = (1.0, 2.0, 3.0)


def toy_runner(*, seed: int = 0, **kwargs: Any) -> LocalRunner:
    """Make a :class:`LocalRunner` with a toy task, to try an optimizer.

    A candidate is one number ``c``. Its program outputs ``c * x`` for the case
    input ``x``. The metric scores ``-abs(c * x - 7 * x)``, so the best candidate
    is 7 and the baseline ``c0`` is 0. The toy Proposer adds a random step
    from -3 to 3 to the first parent. The step comes from ``seed`` and the
    item, so the same item gives the same candidate value.

    The case inputs are :data:`TOY_CASES`. A run's id names its candidate and
    case, so the same program gets the same ids.

    Args:
        seed: The seed of the toy Proposer.
        **kwargs: Passed to :class:`LocalRunner`.

    Returns:
        The runner. Its optimizer input is :func:`toy_input`.
    """
    cases = TOY_CASES
    values: dict[str, float] = {"c0": 0.0}
    outputs: dict[str, tuple[float, float]] = {}
    lock = threading.Lock()

    def edit(item: dict[str, Any]) -> dict[str, Any]:
        parents = item.get("parents")
        if not isinstance(parents, list) or not parents or parents[0] not in values:
            raise ValueError("parents must name a known candidate first.")
        canonical = json.dumps(item, sort_keys=True)
        rng = random.Random(f"{seed}:{canonical}")
        with lock:
            # The same item gives the same candidate, also when it is sent again.
            key = "c" + hashlib.sha256(canonical.encode()).hexdigest()[:8]
            values.setdefault(key, values[parents[0]] + rng.randint(-3, 3))
            return {"candidate": key, "summary": f"value {values[key]:g}"}

    def run(item: dict[str, Any]) -> dict[str, Any]:
        candidate, case = item.get("candidate"), item.get("case")
        if candidate not in values:
            raise ValueError(f"There is no candidate {candidate!r}.")
        if isinstance(case, bool) or not isinstance(case, int) or not 0 <= case < len(cases):
            raise ValueError(f"case must be an index from 0 to {len(cases) - 1}.")
        x = cases[case]
        key = f"r-{candidate}-{case}"
        with lock:
            outputs[key] = (values[candidate] * x, 7 * x)
        return {"run": key, "output": outputs[key][0], "elapsed_s": 0.0}

    def eval(item: dict[str, Any]) -> dict[str, Any]:
        if item.get("run") not in outputs:
            raise ValueError(f"There is no run {item.get('run')!r}.")
        output, expected = outputs[item["run"]]
        score = -abs(output - expected)
        return {"score": score, **({} if score == 0 else {"feedback": f"Off by {-score:g}."})}

    return LocalRunner(edit, run, eval, **kwargs)


def toy_input(edits: int = 8) -> dict[str, Any]:
    """Return the optimizer input of a :func:`toy_runner`.

    Args:
        edits: The edit budget.

    Returns:
        The baseline ``c0``, the case count, the budget and the direction.
    """
    return {
        "baseline": "c0",
        "cases": len(TOY_CASES),
        "budget": {"edits": edits},
        "direction": "maximize",
    }


def main(argv: Sequence[str] | None = None) -> int:
    """Run an optimizer command against the toy task, and print its output and the calls.

    Args:
        argv: The arguments; ``None`` reads ``sys.argv``.

    Returns:
        The exit code: 0 when the command succeeds, 1 when it fails.
    """
    parser = argparse.ArgumentParser(
        prog="python -m openascent.optimize",
        description="Run an optimizer command against a local toy runner.",
    )
    parser.add_argument("--edits", type=int, default=8, help="The edit budget (default 8).")
    parser.add_argument("--seed", type=int, default=0, help="The toy Proposer's seed.")
    parser.add_argument("command", nargs=argparse.REMAINDER, help="The optimizer command.")
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("give the optimizer command after --")
    with toy_runner(seed=args.seed) as runner:
        try:
            output = runner.call(command, toy_input(args.edits))
        except AscentError as error:
            print(f"The optimizer failed: {error}", file=sys.stderr)
            return 1
    print(json.dumps({"output": output, "calls": runner.calls}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Tests of the optimizer SDK and its wire protocol, against the local fake runner.

The shell example needs curl and jq. Its test reports skipped when one is
absent, or fails with ``ASCENT_REQUIRE_TOOLCHAINS=1`` (set on CI).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from itertools import count
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

import openascent
from openascent import ExitCodeError, LocalRunner, OptimizeError, Sdk, StageError, run_optimizer
from openascent.optimize import (
    STEPS,
    call_id,
    main,
    step_variable,
    toy_input,
    toy_runner,
)
from openascent.schema import contract_schema

ROOT = Path(__file__).resolve().parent.parent
BEST_OF_N = ROOT / "examples" / "optimizer_best_of_n" / "optimizer.py"
SHELL = ROOT / "examples" / "optimizer_shell" / "optimizer.sh"

# A hill climber that can crash on purpose after CRASH_AT step calls, to test a restart.
HILL_CLIMBER = """
import os

from openascent import run_optimizer

CRASH_AT = int(os.environ.get("CRASH_AT") or 0)


def optimize(sdk):
    best, best_total, calls = sdk.input["baseline"], None, 0
    for round in range(sdk.input["budget"]["edits"]):
        [edit] = sdk.edit([{"parents": [best], "context": {"round": round}}])
        cases = range(sdk.input["cases"])
        runs = sdk.run([{"candidate": edit["candidate"], "case": k} for k in cases])
        scores = sdk.eval([{"run": run["run"]} for run in runs])
        total = sum(score["score"] for score in scores)
        if best_total is None or total > best_total:
            best, best_total = edit["candidate"], total
        calls += 3
        if CRASH_AT and calls >= CRASH_AT:
            os._exit(3)
    return {"best": best, "total": best_total}


run_optimizer(optimize)
"""


def need(tool: str) -> None:
    """Skip the test when a tool is absent, or fail it when CI requires the tool.

    Args:
        tool: The command name.
    """
    if shutil.which(tool) is None:
        message = f"{tool} is not installed"
        if os.environ.get("ASCENT_REQUIRE_TOOLCHAINS") == "1":
            pytest.fail(message + " and ASCENT_REQUIRE_TOOLCHAINS=1")
        pytest.skip(message)


def check_exchanges(runner: LocalRunner) -> None:
    """Check each request and success answer against the protocol in the schema.

    Args:
        runner: A runner that served calls.
    """
    defs = contract_schema()["$defs"]
    for step, request, answer in runner.exchanges:
        for kind, body in (("request", request), ("answer", answer)):
            if kind == "answer" and "output" not in answer:
                continue
            validator = Draft202012Validator(
                {"$defs": defs, "$ref": f"#/$defs/optimizer_{step}_{kind}"}
            )
            validator.validate(body)


def counting_runner(**kwargs: Any) -> LocalRunner:
    """Make a toy runner whose edit gives a new candidate id at each call: n1, n2, ...

    The same item gives a new id when it is sent to the edit work again, as a
    real Proposer does. So only the step log can give a restarted program the
    same results.

    Args:
        **kwargs: Passed to :class:`LocalRunner`.

    Returns:
        The runner.
    """
    toy = toy_runner()
    edit_toy, run_toy, eval_toy = (toy._work[step] for step in ("edit", "run", "eval"))
    real = {"c0": "c0"}
    numbers = count(1)
    lock = threading.Lock()

    def edit(item: dict[str, Any]) -> dict[str, Any]:
        made = edit_toy({**item, "parents": [real[p] for p in item["parents"]]})
        with lock:
            name = f"n{next(numbers)}"
            real[name] = made["candidate"]
        return {**made, "candidate": name}

    def run(item: dict[str, Any]) -> dict[str, Any]:
        return run_toy({**item, "candidate": real[item["candidate"]]})

    return LocalRunner(edit, run, eval_toy, **kwargs)


def sdk_for(runner: LocalRunner, input: object = None, **kwargs: Any) -> Sdk:
    """Make an SDK whose step URLs point at a runner.

    Args:
        runner: A started runner.
        input: The optimizer's input.
        **kwargs: Passed to :class:`Sdk`.

    Returns:
        The SDK.
    """
    urls = {step: runner.env()[step_variable(step)] for step in STEPS}
    return Sdk(input, urls=urls, **kwargs)


def test_the_protocol_is_in_the_schema() -> None:
    """``$defs`` holds a request and an answer for each step, and the optimizer's files."""
    defs = contract_schema()["$defs"]
    Draft202012Validator.check_schema(contract_schema())
    for step in STEPS:
        assert {f"optimizer_{step}_request", f"optimizer_{step}_answer"} <= set(defs)
        assert step_variable(step) in defs[f"optimizer_{step}_request"]["description"]
    assert {"optimizer_input", "optimizer_output"} <= set(defs)


def test_the_step_variables_have_the_stage_form() -> None:
    """Each step URL is a stage URL, so the name rule of stages holds."""
    assert [step_variable(step) for step in STEPS] == [
        "ASCENT_STAGE_EDIT_URL",
        "ASCENT_STAGE_RUN_URL",
        "ASCENT_STAGE_EVAL_URL",
        "ASCENT_STAGE_HISTORY_URL",
        "ASCENT_STAGE_MEMORY_URL",
        "ASCENT_STAGE_LOG_URL",
    ]


def test_a_call_id_is_stable_and_names_its_items() -> None:
    """The same place and items give the same id; another item or place gives a new one."""
    items = [{"parents": ["c0"], "context": {"b": 1, "a": 2}}]
    reordered = [{"context": {"a": 2, "b": 1}, "parents": ["c0"]}]

    assert call_id(1, "edit", items) == call_id(1, "edit", reordered)
    assert call_id(1, "edit", items).startswith("1-edit-")
    assert call_id(2, "edit", items) != call_id(1, "edit", items)
    assert call_id(1, "edit", [{"parents": ["c1"]}]) != call_id(1, "edit", items)
    assert call_id(2, "edit", items, "1-run-a") != call_id(2, "edit", items, "1-run-b")


def test_a_changed_call_gives_new_ids_to_every_later_call() -> None:
    """The ids chain, so a program that takes another path never gets stale answers."""
    with toy_runner() as runner:
        first = sdk_for(runner)
        first.edit([{"parents": ["c0"], "context": 1}])
        [old] = first.history([{}])
        second = sdk_for(runner)
        second.edit([{"parents": ["c0"], "context": 2}])
        [new] = second.history([{}])

    assert len(old["events"]) == 1
    assert len(new["events"]) == 2
    assert runner.calls["history"] == 2


def test_each_step_takes_a_list_and_gives_a_list() -> None:
    """edit, run and eval work on many items in one call; one result for each, in order."""
    with toy_runner() as runner:
        sdk = sdk_for(runner)
        edits = sdk.edit([{"parents": ["c0"], "context": {"sample": i}} for i in range(4)])
        runs = sdk.run([{"candidate": e["candidate"], "case": 1} for e in edits])
        scores = sdk.eval([{"run": r["run"]} for r in runs])

    assert len(edits) == len(runs) == len(scores) == 4
    assert [r["run"] for r in runs] == [f"r-{e['candidate']}-1" for e in edits]
    assert all(isinstance(s["score"], float) and s["score"] <= 0 for s in scores)
    assert runner.calls == {"edit": 1, "run": 1, "eval": 1, "history": 0, "memory": 0, "log": 0}
    check_exchanges(runner)


def test_a_failed_item_gives_an_error_result_and_the_others_still_run() -> None:
    """One bad item does not fail the call."""
    with toy_runner() as runner:
        sdk = sdk_for(runner)
        results = sdk.run([{"candidate": "c0", "case": 0}, {"candidate": "nope", "case": 0}])

    assert results[0]["run"] == "r-c0-0"
    assert results[1] == {"error": "ValueError: There is no candidate 'nope'."}
    check_exchanges(runner)


def test_history_memory_and_log() -> None:
    """history reads the events of this run or of the repository; memory lasts; log records."""
    past = [
        {
            "index": 0,
            "run_id": "old",
            "step": "eval",
            "call_id": "1-eval-x",
            "item": {"run": "r"},
            "result": {"score": 1.0},
        }
    ]
    with toy_runner(run_id="now", past_events=past, memory={"seen": 1}) as runner:
        sdk = sdk_for(runner)
        [edit] = sdk.edit([{"parents": ["c0"]}])
        [run] = sdk.run([{"candidate": edit["candidate"], "case": 0}])
        sdk.eval([{"run": run["run"]}])
        this_run, repository, evals, page = sdk.history(
            [{}, {"scope": "repository"}, {"steps": ["eval"]}, {"after": 2, "limit": 1}]
        )
        memory = sdk.memory(
            [
                {"op": "get", "key": "seen"},
                {"op": "set", "key": "best", "value": {"candidate": edit["candidate"]}},
                {"op": "list", "prefix": ""},
                {"op": "delete", "key": "seen"},
                {"op": "get", "key": "seen"},
            ]
        )
        logs = sdk.log([{"event": "round", "fields": {"n": 1}}])
        check_exchanges(runner)
        [bad] = sdk.memory([{"op": "set", "key": "no value"}])

    assert [e["step"] for e in this_run["events"]] == ["edit", "run", "eval"]
    assert [e["index"] for e in this_run["events"]] == [1, 2, 3]
    assert this_run["next"] == 4
    assert [e["run_id"] for e in repository["events"]] == ["old", "now", "now", "now"]
    [scored] = evals["events"]
    assert scored["step"] == "eval" and scored["item"] == {"run": run["run"]}
    assert scored["result"]["score"] <= 0
    assert [e["step"] for e in page["events"]] == ["run"] and page["next"] == 3
    assert memory == [
        {"found": True, "value": 1},
        {},
        {"keys": ["best", "seen"]},
        {},
        {"found": False, "value": None},
    ]
    assert bad == {"error": "ValueError: set needs a value."}
    assert runner.memory == {"best": {"candidate": edit["candidate"]}}
    assert logs == [{}]
    assert runner.logs == [{"event": "round", "fields": {"n": 1}}]


def test_the_python_example_runs_against_the_fake_runner() -> None:
    """The Best-of-N example finds a candidate at least as good as the baseline."""
    with toy_runner() as runner:
        output = runner.call([sys.executable, str(BEST_OF_N)], toy_input(edits=6))

    assert output["best"] in {"c0"} | {e["result"].get("candidate") for e in runner.events}
    assert output["score"] >= -14.0  # the baseline's mean score on the toy task
    assert runner.calls == {"edit": 1, "run": 1, "eval": 1, "history": 0, "memory": 2, "log": 1}
    [record] = runner.memory["best-of-n/runs"]
    assert record == {"n": 6, "best": output["best"], "score": output["score"]}
    check_exchanges(runner)


def test_the_python_example_learns_across_runs() -> None:
    """A second run on the same repository reads what the first run left in memory."""
    with toy_runner() as first:
        first.call([sys.executable, str(BEST_OF_N)], toy_input(edits=2))
    with toy_runner(memory=first.memory, run_id="second") as second:
        second.call([sys.executable, str(BEST_OF_N)], toy_input(edits=2))

    assert len(second.memory["best-of-n/runs"]) == 2
    assert second.logs[0]["fields"]["past_runs"] == 1


def test_the_shell_example_runs_against_the_fake_runner() -> None:
    """A plain shell command with curl and jq, and no library, is an optimizer too."""
    need("curl")
    need("jq")
    with toy_runner() as runner:
        output = runner.call([str(SHELL)], toy_input(edits=5))

    assert output["score"] >= -42.0  # the baseline's total score on the toy task
    assert runner.calls == {"edit": 5, "run": 6, "eval": 6, "history": 0, "memory": 0, "log": 1}
    assert runner.logs == [{"event": "hill-climb", "fields": {"best": output["best"]}}]
    check_exchanges(runner)


def test_a_restarted_shell_optimizer_is_answered_from_the_step_log() -> None:
    """The shell example's ids are stable, so a second start does no work twice.

    The first start stops after two of four rounds; the second start does all
    four. Its result is the same as one start of four rounds, with the same work.
    """
    need("curl")
    need("jq")
    with counting_runner() as clean:
        expected = clean.call([str(SHELL)], toy_input(edits=4))
    with counting_runner() as runner:
        runner.call([str(SHELL)], toy_input(edits=2))
        output = runner.call([str(SHELL)], toy_input(edits=4))
        again = runner.call([str(SHELL)], toy_input(edits=4))

    assert output == again == expected
    # Each start logs once at its end; the log id names its round count.
    assert runner.calls == {**clean.calls, "log": 2}


def test_a_failed_step_stops_the_shell_optimizer() -> None:
    """sh has no pipefail, so the example checks each call; a broken step is an error."""
    need("curl")
    need("jq")
    with toy_runner() as runner:
        env = {**os.environ, **runner.env(), "ASCENT_STAGE_EDIT_URL": "http://127.0.0.1:1/edit"}
        with pytest.raises(ExitCodeError):
            openascent.call_run((str(SHELL),), toy_input(edits=2), timeout_s=60, env=env)


def test_a_python_optimizer_restarted_mid_run_gets_the_same_results_with_no_second_call(
    tmp_path: Path,
) -> None:
    """A crash after two rounds, then a restart: the finished calls come from the step log.

    Args:
        tmp_path: Folder for the optimizer file.
    """
    script = tmp_path / "optimizer.py"
    script.write_text(HILL_CLIMBER)
    command = [sys.executable, str(script)]
    with counting_runner() as clean:
        expected = clean.call(command, toy_input(edits=4))

    with counting_runner() as runner:
        with pytest.raises(ExitCodeError):
            _crash(runner, command)
        finished = dict(runner.step_log)
        assert len(finished) == 6  # two rounds of edit, run and eval
        output = runner.call(command, toy_input(edits=4))

    # The edit ids count up at each edit, so equal ids prove the answers came from the log.
    assert output == expected and output["best"].startswith("n")
    # Each call did the work once: the same counts as a run with no crash.
    assert runner.calls == clean.calls
    # The six finished calls were sent again, and answered from the step log.
    assert len(runner.exchanges) == sum(runner.calls.values()) + 6
    replayed = [request["input"]["call_id"] for _, request, _ in runner.exchanges[6:12]]
    assert replayed == list(finished)
    check_exchanges(runner)


def _crash(runner: LocalRunner, command: list[str]) -> None:
    """Start the optimizer with ``CRASH_AT=6``, so it dies after its sixth step call.

    Args:
        runner: The runner.
        command: The optimizer command.
    """
    env = {**os.environ, **runner.env(), "CRASH_AT": "6"}
    openascent.call_run(tuple(command), toy_input(edits=4), timeout_s=60, env=env)


def test_an_sdk_restarted_in_process_sends_the_same_ids() -> None:
    """A new Sdk for the same program sends the same call ids and gets the same answers."""
    with toy_runner() as runner:
        first = sdk_for(runner)
        a = first.edit([{"parents": ["c0"]}])
        b = first.run([{"candidate": a[0]["candidate"], "case": 0}])
        calls = dict(runner.calls)
        again = sdk_for(runner)
        assert again.edit([{"parents": ["c0"]}]) == a
        assert again.run([{"candidate": a[0]["candidate"], "case": 0}]) == b
        assert runner.calls == calls
        again.eval([{"run": b[0]["run"]}])

    assert runner.calls["eval"] == 1


def test_a_reused_call_id_with_other_items_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The runner never answers other items from an old call.

    The steps are stage calls, so the stage helper ``openascent.call`` can send one too.

    Args:
        monkeypatch: Sets the stage variable.
    """
    with toy_runner() as runner:
        monkeypatch.setenv("ASCENT_STAGE_EDIT_URL", runner.env()["ASCENT_STAGE_EDIT_URL"])
        answer = openascent.call("edit", {"call_id": "a", "items": [{"parents": ["c0"]}]})
        assert answer == openascent.call("edit", {"call_id": "a", "items": [{"parents": ["c0"]}]})
        with pytest.raises(StageError, match="status 409.*other items"):
            openascent.call("edit", {"call_id": "a", "items": [{"parents": ["c0"], "x": 1}]})
        with pytest.raises(StageError, match="status 400"):
            openascent.call("edit", ["not", "an", "object"])

    assert [item.keys() for item in answer["items"]] == [{"candidate", "summary"}]
    assert runner.calls["edit"] == 1


class _Flaky(LocalRunner):
    """A runner that answers 503 to the first try of each call, as one that restarts."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.tries: dict[str, int] = {}

    def handle(self, step: str, body: bytes) -> tuple[int, dict[str, Any]]:
        key = json.loads(body)["input"]["call_id"]
        self.tries[key] = self.tries.get(key, 0) + 1
        if self.tries[key] == 1:
            return 503, {"error": "The runner is restarting."}
        return super().handle(step, body)


def test_the_sdk_retries_a_call_the_runner_could_not_take() -> None:
    """A 503 is sent again with the same id, so the work is done once."""
    toy = toy_runner()
    with _Flaky(toy._work["edit"], toy._work["run"], toy._work["eval"]) as runner:
        [edit] = sdk_for(runner, backoff_s=0).edit([{"parents": ["c0"]}])
        with pytest.raises(OptimizeError, match="status 503") as caught:
            sdk_for(runner, retries=0).run([{"candidate": "c0", "case": 0}])

    assert "candidate" in edit
    assert list(runner.tries.values()) == [2, 1]
    assert runner.calls["edit"] == 1
    assert (caught.value.status, caught.value.retryable) == (503, True)


def test_an_unreachable_runner_fails_after_the_retries() -> None:
    """A refused connection is retryable, and fails when the retries run out."""
    sdk = Sdk(urls={"edit": "http://127.0.0.1:1/edit"}, retries=1, backoff_s=0)
    with pytest.raises(OptimizeError, match="cannot be reached") as caught:
        sdk.edit([{"parents": ["c0"]}])
    assert caught.value.retryable and caught.value.status is None


class _Short(LocalRunner):
    """A runner that gives one result too few."""

    def handle(self, step: str, body: bytes) -> tuple[int, dict[str, Any]]:
        return 200, {"output": {"items": []}}


@pytest.mark.parametrize(
    ("make", "items", "error", "match"),
    [
        (None, "not a list", ValueError, "must be a list of dicts"),
        (None, [1], ValueError, "must be a list of dicts"),
        (None, [{"x": float("nan")}], ValueError, "not strict JSON"),
        ("absent", [{"parents": ["c0"]}], OptimizeError, "ASCENT_STAGE_EDIT_URL is absent"),
        ("short", [{"parents": ["c0"]}], OptimizeError, "0 results for 1 items"),
    ],
)
def test_bad_calls_and_bad_answers_fail(make, items, error, match) -> None:
    """A bad item list sends nothing; a missing step or a bad answer is an OptimizeError.

    Args:
        make: Which SDK to use.
        items: The edit items.
        error: The expected error type.
        match: A part of the message.
    """
    if make == "short":
        runner = _Short(lambda i: i, lambda i: i, lambda i: i)
        with runner:
            with pytest.raises(error, match=match):
                sdk_for(runner).edit(items)
        return
    sdk = Sdk(urls={} if make == "absent" else {"edit": "http://127.0.0.1:1/edit"}, retries=0)
    with pytest.raises(error, match=match):
        sdk.edit(items)


def test_an_empty_list_sends_nothing() -> None:
    """No items, no call, and no place in the call order."""
    assert Sdk(urls={}).edit([]) == []


@pytest.mark.parametrize(("retries", "backoff"), [(-1, 0), (True, 0), (1, -1), (1, float("nan"))])
def test_bad_retry_settings_fail(retries, backoff) -> None:
    """retries is an integer from 0 and backoff_s a number from 0.

    Args:
        retries: The retries value.
        backoff: The backoff value.
    """
    with pytest.raises(ValueError):
        Sdk(retries=retries, backoff_s=backoff)


def test_run_optimizer_follows_the_two_file_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The optimizer reads ``{"input": ...}`` and writes ``{"output": ...}``, like a candidate.

    Args:
        tmp_path: Folder for the files.
        monkeypatch: Sets the variables.
    """
    source, target = tmp_path / "in.json", tmp_path / "out.json"
    source.write_text(json.dumps({"input": {"baseline": "c0", "cases": 0}}))
    monkeypatch.setenv("ASCENT_INPUT", str(source))
    monkeypatch.setenv("ASCENT_OUTPUT", str(target))

    run_optimizer(lambda sdk: {"best": sdk.input["baseline"]})

    assert json.loads(target.read_text()) == {"output": {"best": "c0"}}
    source.write_text(json.dumps({"baseline": "c0"}))
    with pytest.raises(OptimizeError, match='exactly {"input": ...}'):
        run_optimizer(lambda sdk: None)
    monkeypatch.delenv("ASCENT_OUTPUT")
    with pytest.raises(OptimizeError, match="ASCENT_OUTPUT is absent"):
        run_optimizer(lambda sdk: None)


def test_the_module_command_runs_an_optimizer_on_the_toy_task(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """``python -m openascent.optimize -- <command>`` prints the output and the calls.

    Args:
        capsys: Captures the printed text.
    """
    assert main(["--edits", "3", "--", sys.executable, str(BEST_OF_N)]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["calls"]["edit"] == 1 and "best" in printed["output"]
    assert main(["--", sys.executable, "-c", "raise SystemExit(4)"]) == 1
    with pytest.raises(SystemExit):
        main([])


def test_the_package_exports_the_sdk() -> None:
    """The SDK names load from the package, and an unknown name still fails."""
    assert openascent.Sdk is Sdk and openascent.run_optimizer is run_optimizer
    assert {"Sdk", "LocalRunner", "OptimizeError", "run_optimizer"} <= set(openascent.__all__)
    with pytest.raises(AttributeError):
        openascent.no_such_name  # noqa: B018


def test_the_module_command_runs_with_no_import_warning() -> None:
    """The package does not load the module early, so ``-m`` runs it once, with no warning."""
    command = [sys.executable, "-W", "error", "-m", "openascent.optimize", "--edits", "1", "--"]
    done = subprocess.run(
        [*command, sys.executable, str(BEST_OF_N)], capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["calls"]["edit"] == 1


def test_a_call_that_is_still_running_is_not_done_twice() -> None:
    """A second copy of a running call, such as a retry, waits for the first answer."""
    done = []

    def slow_edit(item: dict[str, Any]) -> dict[str, Any]:
        done.append(item)
        time.sleep(0.3)
        return {"candidate": f"c{len(done)}"}

    with LocalRunner(slow_edit, lambda i: i, lambda i: i) as runner:
        body = json.dumps({"input": {"call_id": "k", "items": [{"parents": ["c0"]}]}}).encode()
        answers: list[object] = []

        def post() -> None:
            request = urllib.request.Request(
                runner.env()["ASCENT_STAGE_EDIT_URL"], data=body, method="POST"
            )
            with urllib.request.urlopen(request) as answer:
                answers.append(json.loads(answer.read()))

        threads = [threading.Thread(target=post) for _ in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert len(done) == 1
    assert answers == [{"output": {"items": [{"candidate": "c1"}]}}] * 3
    assert runner.calls["edit"] == 1


def test_a_bad_url_is_not_retried() -> None:
    """A URL that cannot be valid fails at once, with no wait."""
    sdk = Sdk(urls={"edit": "http://127.0.0.1:port/edit"}, retries=5, backoff_s=10)
    started = time.monotonic()
    with pytest.raises(OptimizeError) as caught:
        sdk.edit([{"parents": ["c0"]}])
    assert not caught.value.retryable
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("direction", ["maximize", "minimize"])
def test_the_python_example_follows_the_direction(direction: str) -> None:
    """The example keeps the candidate with the best mean in the run's direction.

    Args:
        direction: The direction of the run.
    """
    with toy_runner() as runner:
        output = runner.call(
            [sys.executable, str(BEST_OF_N)], {**toy_input(edits=6), "direction": direction}
        )

    candidate_of = {
        e["result"]["run"]: e["item"]["candidate"] for e in runner.events if e["step"] == "run"
    }
    totals: dict[str, float] = {}
    for event in runner.events:
        if event["step"] == "eval":
            name = candidate_of[event["item"]["run"]]
            totals[name] = totals.get(name, 0.0) + event["result"]["score"]
    pick = min if direction == "minimize" else max
    assert totals[output["best"]] == pick(totals.values())


def test_the_shell_example_keeps_text_with_line_breaks() -> None:
    """A summary or feedback with ``\\n`` reaches jq intact, also when /bin/sh is dash."""
    need("curl")
    need("jq")
    toy = toy_runner()
    edit_toy, run_toy, eval_toy = (toy._work[step] for step in ("edit", "run", "eval"))

    def edit(item: dict[str, Any]) -> dict[str, Any]:
        return {**edit_toy(item), "summary": "line one\nline two \\n"}

    def eval(item: dict[str, Any]) -> dict[str, Any]:
        return {**eval_toy(item), "feedback": "a\nb"}

    with LocalRunner(edit, run_toy, eval) as runner:
        output = runner.call([str(SHELL)], toy_input(edits=3))

    assert output["score"] >= -42.0
    assert runner.calls["edit"] == 3

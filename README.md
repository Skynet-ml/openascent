# OpenAscent

Define a metric. The machine climbs it.

OpenAscent is an open standard for optimization runs.
You write a metric that gives a score to the output of a program.
A runner changes the program, measures each version with your metric, and keeps the versions that score better.

This repository holds the reference Python package of the standard.
It implements the runner side of the rule below and the `ascent` command.

## The two-file rule

A component is a metric or a candidate program. You can write it in any language. It needs no library.
It obeys one rule:

1. Read the JSON file that the `ASCENT_INPUT` environment variable names.
2. Write the JSON file that the `ASCENT_OUTPUT` environment variable names.
3. Exit with code 0.

The runner starts the command with an empty stdin.
Each call gets a new directory and a new output path. The runner tries to remove the directory after the call.
A command that moves or links its directory away, or makes a directory that the runner cannot remove, can leave files behind.
The result of the call does not change then.
What the command prints on stdout and stderr is log text. It is never part of the result, so a debug print cannot change the result.

## The two kinds of call

### Run call (a candidate program or a stage)

| File | Field | Type | Required |
| --- | --- | --- | --- |
| input | `input` | any JSON value | yes |
| output | `output` | any JSON value, also `null` | yes |

The input file holds exactly `{"input": ...}`.
The output file must hold exactly one object with exactly one key: `{"output": ...}`.

### Metric call

| File | Field | Type | Required |
| --- | --- | --- | --- |
| input | `input` | any JSON value: the case input | yes |
| input | `expected` | any JSON value: the expected answer | no; absent when the case has none |
| input | `output` | any JSON value: the candidate's output | yes |
| input | `elapsed_s` | number: seconds the candidate took | no; present when the runner measured it |
| output | `score` | finite number | yes |
| output | `feedback` | string | no |
| output | `scores` | object of named scores | no |
| output | `scores.<name>.score` | finite number | yes, in each named score |
| output | `scores.<name>.feedback` | string | no |

A metric must ignore input keys that it does not know. The standard can add a key later.

### The metric answer object

```json
{
  "score": 0.78,
  "feedback": "Misses short names.",
  "scores": {
    "precision": {"score": 0.90},
    "recall": {"score": 0.69, "feedback": "Misses names under 4 letters."}
  }
}
```

- Only `score` ranks versions. The named scores and the feedback help a person or an optimizer understand the score.
- A named score has no parts of its own.
- Every other form is an error: a bare number, an array, a named score that is a plain number, an unknown key, or `null` for any key.
- `true` and `false` are not numbers. `NaN`, `Infinity`, `-Infinity` and a number too large for a float are errors.
- The file must be UTF-8 JSON. A duplicate key in one object is an error.

The check finds every mistake in one pass and reports all of them in one error.
Each problem names its key path, for example `scores.recall.score`.

## Failures

The runner never invents a score. A failure is a typed error, never a score of 0.
Each error type has a stable `code`:

| Code | Cause |
| --- | --- |
| `start_failed` | The command cannot start: it is not found or not executable, the function file does not exist, or the working directory or the environment is not valid. A relative function path with a current directory that no longer exists also gives this code. |
| `time_limit` | The command ran longer than the time limit. The runner kills its whole process group. A process that leaves the group (for example with `setsid`) is not stopped; that needs an OS sandbox. |
| `nonzero_exit` | The command exited with a code that is not 0. The error keeps the code, the tail of stderr and the tail of stdout. |
| `no_output` | The command wrote no output file. |
| `bad_output_file` | The output path is a symbolic link or a hard link, or not a regular file, the runner cannot open the file, or the file is larger than the size limit (1 MiB by default). The runner reads the output through the call directory that it made, so a command that swaps that directory cannot redirect the read. |
| `invalid_json` | The output file is not strict JSON: not UTF-8, a `NaN` or `Infinity` token, a float literal that overflows (`1e400`), an integer longer than the digit limit of the Python interpreter (4300 digits by default), a duplicate key, or a lone surrogate escape such as `"\ud800"`. |
| `invalid_form` | The output file is valid JSON but not the valid form, for example a metric result with no `score`, or a `score` that is an integer too large for a float. A large integer in a run output is valid. |

Every error after the command runs keeps the tails of stdout and stderr in `error.stdout` and `error.stderr`. A `start_failed` error has empty tails.

## The two entry forms

- A command: a list of strings, for example `["./metric.sh"]` or `["node", "metric.mjs"]`.
- A Python function: the string `"path/file.py:function"`.

The function form obeys the same two-file rule. The package starts a child Python process with the same interpreter.
The child loads the file, calls the function, and writes the output file. The time limit and all checks apply the same way to both forms.

- In a run call, the child calls `function(input_value)` and writes `{"output": <return value>}`.
- In a metric call, the child calls the function with the input fields that it names as parameters: `input`, `expected`, `output`, `elapsed_s`. A function with `**kwargs` gets every field. The child gives each value by name, so a positional-only parameter (before a `/`) with no default is an error with exit code 2. The return value is the metric answer object.
- A dict in the return value must have string keys only. A key that is not a string is a `nonzero_exit` failure with exit code 2.
- An exception in the function is a `nonzero_exit` failure. The traceback is in stderr.

## The `ascent score` command

`ascent score --entry <entry> --input <file> [--timeout <seconds>]` runs one metric call in the current directory.
It prints the checked answer as JSON on stdout and exits with code 0.
On a failure it prints the error code and message on stderr and exits with code 1.
On a usage error it prints the usage and a message on stderr and exits with code 2.
A usage error is a bad argument, or an input file that the command cannot read, that is not JSON, or that is not a valid metric input.
The default time limit is 60 seconds. The command needs no account and no network.

`--entry` is `path/file.py:function`, or a command line that the command splits like a shell does.
The command splits the value like a shell line in both forms. Put a path that has a space in inner quotes, for example `--entry "'my dir/m.py:score'"`.

Try the shell example. It needs [jq](https://jqlang.org):

```sh
cd examples/shell
ascent score --entry ./metric.sh --input ../case.json
```

It prints:

```json
{"score": 1.0}
```

The `examples` folder holds the same exact-match metric in Python, Node.js, Go, Rust and POSIX sh.

## The `ascent check --image` command

`ascent check --image --role <candidate|metric>` runs inside a box and checks that the box image speaks the protocol.
The user image only gives the tools. The OpenAscent package in the image speaks the protocol.
A runner runs this command in each image before the run. A non-zero exit fails the run.
The command needs no network. A role runs at most three subprocesses, and each one stops after 8 seconds, so a role ends in about 24 seconds.

The `metric` role checks:

| Check | What it proves |
| --- | --- |
| `python_runtime` | The trusted Python runtime exists and runs. The report gives its absolute path in `python`. |
| `ascent_score` | `ascent score` works end to end with that runtime: a built-in sample metric gets a sample input and returns a valid result. |
| `temp_dir` | A temporary directory is writable. |

The `candidate` role checks:

| Check | What it proves |
| --- | --- |
| `ascent_command` | The `ascent` command is on `PATH` and runs. |
| `package_import` | The Python runtime imports the `openascent` package at the version of the command. |
| `shell` | A shell at `/bin/sh` runs a command. |
| `temp_dir` | A temporary directory is writable. |

The trusted Python runtime is the interpreter that runs the `ascent` command.

The command prints one JSON object on stdout:

```json
{
  "sdk_version": "<version>",
  "protocol_version": 1,
  "role": "metric",
  "python": "/usr/local/bin/python3.12",
  "ok": true,
  "checks": [
    {"name": "python_runtime", "ok": true, "message": "/usr/local/bin/python3.12 runs Python 3.12.16."},
    {"name": "ascent_score", "ok": true, "message": "The sample metric returned a valid result with score 1.0."},
    {"name": "temp_dir", "ok": true, "message": "/tmp is writable."}
  ]
}
```

- `sdk_version` is the version of the installed package. `protocol_version` is the version of the protocol that the package speaks.
- `ok` is `true` exactly when each check passed.
- `python` is present only for the `metric` role. It is `null` when the `python_runtime` check failed.
- The exit code is 0 when each check passed, and 1 when a check failed.
- No `--role`, a wrong role, `--image` with a file, or `--role` with no `--image` is a usage error: the command prints the usage on stderr and exits with code 2.

To add the package to any image, add one line with a pinned version, for example in a Dockerfile:

```dockerfile
RUN pip install openascent==<version>
```

`ascent check --image` ships in 0.2.0, so pin 0.2.0 or a later release.

The image needs Python 3.11 or later. On Python 3.11, pin 0.4.1 or a later release. Earlier releases need Python 3.12 or later.

## A short metric

In bash, with jq:

```bash
#!/bin/bash
jq -c '{score: (if .output == .expected then 1 else 0 end)}' "$ASCENT_INPUT" > "$ASCENT_OUTPUT"
```

In Python, in the function form (`metric.py:score`):

```python
def score(output, expected=None):
    return {"score": 1.0 if output == expected else 0.0}
```

## The metric direction

The contract key `[metric] direction` tells the runner which way is better: `"maximize"` or `"minimize"`.
The default is `"maximize"`. The result of a metric is one finite number with no direction in it.
The contract file is `ascent.toml`. The next section tells how the package reads it.

## The contract file `ascent.toml`

The module `openascent.contract` reads and checks `ascent.toml`. It uses only the Python standard library.

- `parse_constraints(raw)` reads the bytes of the file and returns the checked contract, a `RepoConstraints`.
- `read_constraints(archive)` reads the file from a repository archive (a gzip tar file). It also checks the files that the contract names: the instructions and rule files, the `.mcp.json` files, the `[data] cases` file and the Dockerfiles.
- An invalid file raises `ConstraintsError`. One check finds every mistake in the file. `error.errors` holds them all, in a fixed order, as `Diagnostic` values.
- Each `Diagnostic` has a `level` (`"error"` or `"warning"`), a `file`, a `line`, a `section`, a `key` and a `message`. The message says what is wrong and how to fix it.
- `line` is the line of the key. When the key is not in the file, it is the line of the section header. When the section is not in the file either, it is `None`.
- A TOML syntax error has the line of the error.
- The text of the error, `error.section` and `error.key` are those of the first diagnostic, for example `"metric"` and `"entry"`. Each is `None` when the error has no such place.
- Only a file that is too large, or that is not valid TOML, stops the check at the first error.
- `read_constraints` checks the named files only when `ascent.toml` itself has no error. When `ascent.toml` has an error, the error lists only the mistakes of `ascent.toml`. Fix them, then check again to see the mistakes of the named files.
- A rule file or a `[data] cases` file reports only its first 100 mistakes, and one more diagnostic says so.
- One error lists at most 500 diagnostics. When there are more, one last diagnostic counts the ones that are not shown, and `error.hidden` holds that number. The count line of `ascent check` gives the full number of errors.
- A valid file has its warnings in `contract.warnings`. No check gives a warning yet.
- `[proposer] entry` and `[proposer] setup` cannot name a key token: `__ASCENT_MODEL_KEY__`, `__APP_API_KEY__` or `__SKYNET_API_KEY__`. A runner fills `__ASCENT_MODEL_KEY__` with the proposer's model key, and an older runner fills the other two, so the key would show in the command text. The proposer reads its key from the `ASCENT_MODEL_KEY` environment variable instead.
- The parser does not convert a value. A value in another form fails, and the error gives the one valid form. For example, `"src/"` must be `"src"`, a host must be in lower case, and a list holds each value once.
- `legacy_forms=True` (a keyword of `parse_constraints` and `read_constraints`) is only for a runner that reads again the contract of a run that started under an older, lenient reader. It accepts each form that the older reader accepted, and gives the same values as that reader:
  - It strips `[setup] command` and `[metric] setup`, and lets them hold any control character, such as a line break or a tab.
  - It cleans a path: spaces around it, `\` between folders, a `/` at the end.
  - It strips each name of a `services` list.
  - It puts a `network` host in lower case.
  - It lets a command `entry` of `[run]`, `[metric]` or a target hold a control character. `[proposer] entry` and `[proposer] setup` still refuse one.
  - It drops a value that a list holds twice, with no error, and keeps the first.
  - `read_constraints` also matches an MCP server `type` in any case, in the `.mcp.json` files that it reads.

  One difference from the older reader is on purpose. A `network` entry must still be a public host, so localhost and private IP addresses fail. The list comes from the repository, and an internal host in it would let a run reach the runner's network. The older reader had no such check.

  All other rules stay the same. New checks keep the default, `False`.

`[optimizer] entry` names your own optimizer command, for example `["python", "optimizer.py"]`. It is a command list, as `[proposer] entry` is. The contract has the value in `optimizer_entry`.
`read_constraints` finds the repository files that the command names, and the run protects them, so that no version can change the search that judges it.
The run protects them also when the runner uses its own optimizer.
See [Optimizers](#optimizers).

The runner gives its own limits as a `RunnerLimits`: the most vCPUs of a box (default 32) and the longest `timeout` of `[run]` and of a stage (default: no maximum).
The defaults are the limits of the Skynet runner.
When the file does not set a value, the parser uses the default cut to the limit: an unset `timeout` is `min(60, max_timeout)`, and an unset stage `vcpus` is `min(2, max_vcpus)`.

```python
from openascent.contract import RunnerLimits, parse_constraints

contract = parse_constraints(raw, limits=RunnerLimits(max_vcpus=8, max_timeout=600))
```

The package does not read the Compose file that `[sandbox] compose` names. The Compose format belongs to the runner.
The parser checks only the path. To read the file, give `read_constraints` a `compose_parser`: a function that gets the text of the file and returns the services.
It raises `ValueError` to refuse the file, and the package turns that into a `ConstraintsError`. With no `compose_parser`, `compose_services` stays empty.

### The box image: `image` or `dockerfile`

`[run]` and `[metric]` can each name the image of their box. The candidate box runs `[run]`, and the metric box runs `[metric]`.
A box sets one of two keys, or neither. A box that sets both fails with one error.

```toml
[run]
entry = "run.py:main"
image = "ghcr.io/acme/box@sha256:<64 lowercase hex characters>"

[metric]
dockerfile = "docker/metric/Dockerfile"
```

- `image` must be pinned by its digest: `name@sha256:<64 lowercase hex characters>`. The name can start with a registry host and a port. Each part of the host starts and ends with a letter or a digit. The name before `@sha256:` can have at most 255 characters. A tag, such as `python:3.12`, can change under a run, so it fails. A tag with a digest fails too: write the digest only.
- `dockerfile` is the repository path of one file. It gets the same path checks as the other keys that name one file. `read_constraints` also checks that the snapshot holds it as a regular file, not a link or a folder.
- The package does not read the Dockerfile, so it does not check its `FROM` line. Pin each `FROM` image by its digest, for example `FROM python@sha256:<digest>`, so that the build gives the same image every time.
- The Dockerfile is always a protected path, so a version cannot change it.
- The build context is the folder of the Dockerfile. No editable path can overlap that folder, so a version cannot change what the image builds from. A protected path that covers the overlap is allowed. This includes the paths that the contract protects automatically: `ascent.toml`, the instructions and rule files, the `mcp` files, the Compose file and the Dockerfiles. The check runs on `[paths] editable` in the file, and again on the editable paths of the run. A Dockerfile at the root of the repository has the whole repository as its context, so put it in its own folder.
- The `[run]` build context cannot overlap a path that only the scorer reads: the `[metric]` files, exploit folder, reference, rule file, `mcp` file and Dockerfile, and the `[data] cases` file. Otherwise the candidate image could copy the hidden scorer. The `[metric]` build context can hold them.
- `read_constraints` refuses a symbolic link or a hard link anywhere in a build context folder, because a link could pull a file from outside the folder into the build.
- The `[metric]` Dockerfile is a scorer-only path, so `scorer_only_paths` lists it. When `[run]` names the same Dockerfile, it stays visible.
- `RoleEnvironment.image` and `RoleEnvironment.dockerfile` hold the values for `run_role` and `metric_role`. Each is `None` when the key is not set, and the runner then uses its own image. `RepoConstraints.dockerfiles` maps `[run]` and `[metric]` to their Dockerfile paths.
- A contract that sets neither key parses exactly as before.

### The `ascent check <file>` command

`ascent check ascent.toml` checks one contract file with the full parser.
It prints one line on stdout for each mistake: `file:line`, the section and key, the level and the message.
A last line counts the errors and the warnings:

```text
ascent.toml:7: [metrc]: error: [metrc] is not a supported section. Did you mean 'metric'?
ascent.toml:6: [paths] editable: error: 'src/' in [paths] editable must be written 'src': '/' between folders, and no space or '/' at the start or the end.
ascent.toml:4: [run] vcpus: error: [run] vcpus must be 1 or an even number from 2 to 32.
3 errors, 0 warnings
```

It exits with code 1 when there is an error. It exits with code 0 when there is no error, also when there are warnings. A valid file prints only `0 errors, 0 warnings`.

A file that the command cannot read is a usage error with exit code 2.
The command checks the file alone. The files that the contract names are not checked, because the command has no repository archive. `read_constraints` checks them.

### The `ascent schema` command

`ascent schema` prints the JSON Schema (draft 2020-12) of `ascent.toml`. The same schema is in the file `ascent.schema.json` at the root of this repository.
An editor can use it to complete and check the keys, for example with Taplo or Even Better TOML:

```toml
#:schema https://raw.githubusercontent.com/Skynet-ml/openascent/main/ascent.schema.json
```

The schema holds the sections, the keys and the type of each value. It cannot hold these rules:

- The rules across sections. For example, a `[metric]` needs a `[run]` or a `[target.<name>]` stage, a command `[metric] entry` needs a `[run]`, and `[proposer] setup` needs `[proposer] entry`.
- The rules on the paths. For example, a path must stay inside the repository, a file that one role sees cannot be hidden from it, and `[paths] protected` cannot protect the whole repository.
- The rules on secrets and hosts. For example, a header holds a secret only as `${NAME}`, a service url must be https on a public host, a `[network]` host must be a public host, and one secret cannot go to two hosts.
- The runner limits. The schema uses the default limits.
- The rules on the files that the contract names.

`ascent check` is the full check. A file that passes the schema can still fail `ascent check`.

## Helper calls

A metric can call helpers: the stages of the run, a judge model, and a log.
The runner gives each helper to the metric as a local URL in an environment variable.
Each call is one HTTP POST with a UTF-8 JSON body and the header `Content-Type: application/json`.
The answer is JSON. A metric in any language needs no library to call a helper.

| Variable | Helper |
| --- | --- |
| `ASCENT_STAGE_<NAME>_URL` | The URL of the stage `<name>`. One variable for each stage. |
| `ASCENT_MODEL_URL` | The base URL of the judge model endpoint. |
| `ASCENT_MODEL` | The name of the judge model. |
| `ASCENT_MODEL_KEY` | The key of the judge model. Empty or absent when the runner adds the key itself. The key holds only visible ASCII characters, with no space or line end. |
| `ASCENT_LOG_URL` | The URL of the log. |

A helper variable is absent when the contract gives the metric no such helper.
A helper call has no time limit of its own. The time limit of the metric call bounds the wait.

### The name rule

`<NAME>` comes from the stage name. Each ASCII letter becomes upper case. Each ASCII digit stays.
Each other character becomes `_`.
Two stage names that give the same `<NAME>` are not valid in one contract.

| Stage | Variable |
| --- | --- |
| `planner` | `ASCENT_STAGE_PLANNER_URL` |
| `planner-v2` | `ASCENT_STAGE_PLANNER_V2_URL` |
| `Judge.Final` | `ASCENT_STAGE_JUDGE_FINAL_URL` |

### Stage call

POST to `ASCENT_STAGE_<NAME>_URL` with the body `{"input": <the stage input>}`.
A success answer has a 2xx status and the body `{"output": <the stage output>}`.

### Model call

POST to `<ASCENT_MODEL_URL>/chat/completions` in the OpenAI chat form, with `model` (the value of `ASCENT_MODEL`) and `messages`.
Send the header `Authorization: Bearer <key>` only when `ASCENT_MODEL_KEY` is not empty.
The text of the answer is at `choices[0].message.content`.

### Log event

POST to `ASCENT_LOG_URL` with one event as the body `{"event": "<name>", "fields": {"<name>": <JSON value>, ...}}`.
A success answer has any 2xx status. The body of the answer is not used.

### The error answer

Each helper gives the same error answer: a status code that is not 2xx and the body `{"error": "<text>"}`.
The runner gives an error answer to a stage call in these four failures:

- The stage is not in the run (an unknown stage).
- The stage failed.
- The stage gave no valid output.
- The stage passed its time limit.

The standard fixes no status code for each failure. The `error` text says which failure occurred.

### The Python helpers

```python
from openascent import StageError, call, llm, log


def score(input, output):
    try:
        facts = call("fact-finder", input)
    except StageError as error:
        return {"score": 0.0, "feedback": f"No facts: {error}"}
    verdict = llm(
        "Answer yes or no: does the text hold the facts?", {"facts": facts, "text": output}
    )
    log("judge", verdict=verdict)
    return {"score": 1.0 if verdict.strip().lower().startswith("yes") else 0.0}
```

- `call(stage, input=None)` returns the output of the stage. It raises `StageError` on a failure.
- `llm(prompt, input=None, images=None)` returns the text of the answer. With `input`, `prompt` is the system message and `input` is the user message. An `input` that is not a string goes as its JSON text. Each image is a URL string (`http://`, `https://` or `data:`), a `pathlib.Path` of a PNG, JPEG, GIF or WebP file, or the bytes of such an image. The helper reads the type of a file from its bytes, not from its name.
- `log(event, /, **fields)` sends one event. A field can have any name, also `event`.
- `llm` and `log` raise `HelperError` on a failure. `StageError` is a kind of `HelperError`. A bad argument raises `ValueError` before any request.
- The helpers do not use the proxy settings of the environment, and do not follow a redirect. An answer larger than 16 MiB is a failure for each helper, also for `log`.

### A stage call with curl

```sh
curl -sS -X POST "$ASCENT_STAGE_FACT_FINDER_URL" \
  -H 'Content-Type: application/json' \
  -d '{"input": "The capital of France"}'
```

It prints the answer, for example `{"output": ["Paris"]}`.

## Optimizers

An optimizer decides which candidates to make, run and score. It is a component too: you can write it in any language.
The runner starts it as a run call, under the two-file rule, and gives it six step URLs.
The optimizer calls three steps to search:

- `edit`: the Proposer makes one new candidate for each item. Reflection is part of the Proposer.
- `run`: a candidate runs on one case for each item. Candidate code may call task models.
- `eval`: the metric scores one run for each item. Metric code may call judges.

Three more steps help it learn and report:

- `history`: the edits, outputs, scores and feedback of this run, or of every run on the repository.
- `memory`: keys and values that last across runs on the repository.
- `log`: log events.

### The optimizer's files

The input file holds `{"input": {...}}` with these keys. A runner can add keys.

| Key | Type | Meaning |
| --- | --- | --- |
| `baseline` | string | The id of the starting candidate. |
| `cases` | integer | How many cases the run has. A run item names a case by its index, from 0. |
| `budget` | object | The limits of the search, for example `{"edits": 20}`. The runner also stops the optimizer at its time limit. |
| `direction` | `"maximize"` or `"minimize"` | Which way the score improves. |

The output file holds `{"output": {"best": "<candidate id>"}}`. `best` is `null` when no candidate is good enough. Other keys are allowed.

Because an optimizer is a plain run call, a later runner can run an optimizer as a candidate, and optimize the optimizer.

### Step calls

Each step is a stage. Its URL is in `ASCENT_STAGE_<STEP>_URL`, with the stage name rule:

| Variable | Step |
| --- | --- |
| `ASCENT_STAGE_EDIT_URL` | edit |
| `ASCENT_STAGE_RUN_URL` | run |
| `ASCENT_STAGE_EVAL_URL` | eval |
| `ASCENT_STAGE_HISTORY_URL` | history |
| `ASCENT_STAGE_MEMORY_URL` | memory |
| `ASCENT_STAGE_LOG_URL` | log |

Each step call is a stage call. POST the body `{"input": {"call_id": "<id>", "items": [<item>, ...]}}`.
A success answer has a 2xx status and the body `{"output": {"items": [<result>, ...]}}`: one result for each item, in item order.
The runner can work on the items of one call in parallel. To work in parallel, put many items in one call.
An item that fails has the result `{"error": "<text>"}`. The other items still have their results.
A call that fails as a whole gets the error answer of the helpers: a status that is not 2xx and `{"error": "<text>"}`.

| Step | Item | Result |
| --- | --- | --- |
| edit | `{"parents": ["<candidate id>", ...], "instruction": "<text>", "context": <any>}`. Only `parents` is required. | `{"candidate": "<new id>", "summary": "<text>"}` |
| run | `{"candidate": "<id>", "case": <index>}` | `{"run": "<run id>", "output": <any>, "elapsed_s": <seconds>}` |
| eval | `{"run": "<run id>"}` | The metric answer object: `score`, and maybe `feedback` and `scores`. |
| history | `{"scope": "run" or "repository", "after": <index>, "limit": <count>, "steps": ["edit", "run", "eval"]}`. Each key is optional. The defaults are `"run"`, 0, 100 and all three steps. | `{"events": [<event>, ...], "next": <index>}`. Pass `next` as `after` to read the next page. |
| memory | `{"op": "get", "key": "<k>"}`, `{"op": "set", "key": "<k>", "value": <any>}`, `{"op": "delete", "key": "<k>"}` or `{"op": "list", "prefix": "<p>"}` | get: `{"found": <bool>, "value": <any>}`. list: `{"keys": [...]}`. set and delete: `{}`. |
| log | `{"event": "<name>", "fields": {...}}` | `{}` |

A history event is `{"index", "run_id", "step", "call_id", "item", "result"}`: one edit, run or eval item and its result.
The memory items of one call apply in order.
`ascent.schema.json` holds the exact form of each body in `$defs`: `optimizer_<step>_request`, `optimizer_<step>_answer`, `optimizer_input` and `optimizer_output`.

### Recovery

The `call_id` names the call. The runner keeps a step log of its finished calls.
When a `call_id` comes again with the same step and items, the runner gives the answer from the log and does not do the work again.
When it comes with other items, the runner gives an error answer.
When it comes while the first call is still running, for example as a retry after a lost connection, the runner waits for the first answer and gives it to both.
So an optimizer that restarts after a crash sends the same ids for its finished calls, gets the same answers at no cost, and goes on from where it stopped.

The runner keeps one step log for each run, not for the repository. A new run starts with an empty log, so it never gets the answers of a past run.

Make each id stable: the same in each start of the same program, and new for each call. For example `round-3-edit`.
The Python SDK makes the id from the call's place in the program, the id of the call before it, and a digest of its items: `<n>-<step>-<digest>`.
The ids chain: when a restarted program makes one call with other items, that call and each call after it get new ids, and the runner does their work again.
A program that makes its own ids, such as the shell example, gets an error answer when it sends an old id with other items. Put what can change in the id, or stop on the error.

### The Python SDK

```python
from openascent import Sdk, run_optimizer


def optimize(sdk: Sdk) -> dict:
    baseline, cases = sdk.input["baseline"], range(sdk.input["cases"])
    edits = sdk.edit([{"parents": [baseline], "context": {"sample": i}} for i in range(4)])
    candidates = [baseline] + [e["candidate"] for e in edits if "candidate" in e]
    pairs = [(c, k) for c in candidates for k in cases]
    runs = sdk.run([{"candidate": c, "case": k} for c, k in pairs])
    # Short form: it assumes that each run succeeds. The example file handles failures.
    scores = sdk.eval([{"run": r["run"]} for r in runs])
    sign = -1 if sdk.input.get("direction") == "minimize" else 1
    totals = dict.fromkeys(candidates, 0.0)
    for (c, _), score in zip(pairs, scores):
        totals[c] += sign * score["score"] if "score" in score else float("-inf")
    return {"best": max(candidates, key=totals.get)}


if __name__ == "__main__":
    run_optimizer(optimize)
```

- `run_optimizer(optimize)` reads the input file, calls `optimize(sdk)`, and writes the return value as the output.
- `sdk.input` is the optimizer's input.
- `sdk.edit`, `sdk.run`, `sdk.eval`, `sdk.history`, `sdk.memory` and `sdk.log` each take a list of item dicts and return a list of result dicts.
- A list with no items sends no call.
- A step call that fails as a whole raises `OptimizeError`, a kind of `HelperError`. A bad item list raises `ValueError` before any request.
- When the runner cannot be reached, or answers 502, 503 or 504, the SDK sends the call again with the same id, 5 times at most, with a wait that doubles from 0.5 s, up to 8 s. So a runner that stays down fails the call after about 15 s. A URL that is not valid fails at once. A retry never does the work twice.
- Make the calls in a fixed order. Do not make step calls from many threads: put the items in one call.

### Try an optimizer

`LocalRunner` is a small runner in one process, for tests. You give it the work of edit, run and eval as one function each. It serves all six steps and keeps a step log.
`python -m openascent.optimize` runs an optimizer command against a toy task on a `LocalRunner`, and prints the output and the count of calls that did work:

```sh
cd examples/optimizer_best_of_n
python -m openascent.optimize -- python optimizer.py
```

In the toy task, a candidate is a number. The baseline `c0` is 0 and the best candidate is 7.
The examples are `examples/optimizer_best_of_n/optimizer.py` (Python, Best-of-N) and `examples/optimizer_shell/optimizer.sh` (POSIX sh with curl and jq, no library).

### An edit call with curl

```sh
curl -sS -X POST "$ASCENT_STAGE_EDIT_URL" \
  -H 'Content-Type: application/json' \
  -d '{"input": {"call_id": "round-1-edit", "items": [{"parents": ["c0"]}]}}'
```

It prints the answer, for example `{"output": {"items": [{"candidate": "c1", "summary": "..."}]}}`.

## The run record

A runner returns one JSON object with the run result: the run record.
When the run opens a pull request, the runner also puts the record in the text of that pull request as a JSON block.
There is no record file in the repository.
A reader uses the record to check a score by hand.

```json
{
  "record_version": 1,
  "contract_sha256": "a7bee4c6b7495cdbb4cd70b2524931ae6c17305eecf855a812c4949ec1431a98",
  "metric_sha256": "4cb4243c16a70758b85e0c463763a1ef6048098b3e14496fb85f45067334e0eb",
  "metric_source": "repository",
  "cases_sha256": null,
  "cases_source": null,
  "base_commit": "0123456789abcdef0123456789abcdef01234567",
  "change_sha256": "18b48432344deb00d1f9ee5a1d55457a1479f62539deecbb79989aa70edf2dc7",
  "baseline_score": 0.3,
  "final_score": 0.9,
  "seed": 7,
  "split": null,
  "image": null,
  "contract_met": true,
  "target_reached": true
}
```

### The keys

The record is a closed object. An unknown key is an error. All keys are required, except the three verdict keys, `metric_setup` and `boxes`.

| Key | Type | Meaning |
| --- | --- | --- |
| `record_version` | the integer `1` or `2` | The version of the record format. Version 2 adds `boxes`. |
| `contract_sha256` | SHA-256 hex | The hash of the bytes of the contract file `ascent.toml`. |
| `metric_sha256` | SHA-256 hex | The hash of the metric files (see the rule below). |
| `metric_source` | `"repository"` or `"request"` | Where the metric files come from. |
| `metric_setup` | string | The `[metric] setup` command of the contract, not empty. Present only when the contract sets one. |
| `cases_sha256` | SHA-256 hex or `null` | The hash of the cases. `null` when the run has no cases. |
| `cases_source` | `"file"`, `"request"` or `null` | Where the cases come from. `null` exactly when `cases_sha256` is `null`. |
| `base_commit` | full commit SHA | The commit of the repository before the change: 40 lowercase hex characters, or 64 in a SHA-256 repository. |
| `change_sha256` | SHA-256 hex or `null` | The hash of the patch text as UTF-8 bytes. `null` when the patch is empty: the hash of zero bytes is not valid here. |
| `baseline_score` | number or `null` | The score before the change. |
| `final_score` | number or `null` | The score after the change. |
| `seed` | integer or `null` | The seed of the run. |
| `split` | object or `null` | How the run split the cases (see below). |
| `image` | string or `null` | The container image that the run used. |
| `boxes` | object | The user box images (see below). Required in a version 2 record. Not permitted in a version 1 record. |
| `contract_met` | boolean | `true` when the result meets the contract. |
| `target_reached` | boolean | Verdict key. `true` when the final score reaches the target. Present only when the contract has a target. |
| `requirements_passed` | boolean | Verdict key. `true` when every requirement passed. Present only when the contract has requirements. |
| `failed_requirements` | array | Verdict key. The requirements that failed. Present only when the contract has requirements. |

A record has both `requirements_passed` and `failed_requirements`, or neither.
`requirements_passed` is `true` exactly when `failed_requirements` is empty.

A SHA-256 hex value is exactly 64 lowercase hex characters. `true` and `false` are not numbers.

The `split` object is closed. It has exactly these keys:

- `rule`: the name of the split rule, a string that is not empty. Skynet uses `pairs` and `single`. Another runner can use its own name.
- `seed`: the seed of the split, an integer or `null`.
- `search`, `validation`, `held_out`: the positions of the cases in each part, arrays of integers that are 0 or more. Position 0 is the first case.

Each entry in `failed_requirements` is a closed object with exactly these keys:
`name` (string), `direction` (`"maximize"` or `"minimize"`), `limit` (number), `value` (number or `null`), `reason` (string).

A runner writes a version 2 record when `[run]` or `[metric]` sets `image` or `dockerfile`. Otherwise it writes version 1.
The `boxes` object is closed. It has one key for each role that sets a user image: `run`, `metric`, or both. It has at least one key.
Each box is a closed object with exactly these keys:

- `digest`: the digest of the image that the box used, `sha256:` and 64 lowercase hex characters.
- `source`: `"image"` or `"dockerfile"`, the contract key that gives the image.
- `input_hash`: the hash of the build inputs, `sha256:` and 64 lowercase hex characters. `null` for `"image"`.
- `build_log`: the reference of the build log, a string that is not empty, for example `image-build:<id>`. `null` for `"image"`.

For `"image"`, `input_hash` and `build_log` are both `null`. For `"dockerfile"`, neither is `null`.

### The hashes

Each hash is a SHA-256 value in lowercase hex.

A file hash is the hash of the bytes of the file on disk, where the runner read the file.
For a file of the repository, these are the bytes in a checkout of `base_commit`.
Usually they are the bytes that git stores. A checkout filter can make them different: a line-end rule in `.gitattributes`, or Git LFS.
Then the checker must make its checkout with the same filters as the runner. The documentation of the runner names them.

This command gives the hash of one file, here of `ascent.toml`:

```sh
python3 -c 'import hashlib,sys; print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())' < ascent.toml
```

`contract_sha256` is the hash of the file `ascent.toml`.

`metric_sha256` is the hash of the metric files: the files that the runner puts where it runs the metric.
The standard does not fix this set of files. The documentation of the runner names it.
Each file gives one part: `<path>\0<length>\0<hash>`.
`<path>` is the path of the file in UTF-8, relative to the repository root, with `/` between folders, and with no `./` and no `/` at the start.
`<length>` is the byte length of the file in decimal. `<hash>` is the SHA-256 hex of the file bytes.
`\0` is one zero byte.
The parts are in sorted path order: the order of the paths as UTF-8 bytes.
The parts join with no byte between them. Each part ends with exactly 64 hex characters, so the join has only one meaning.
`metric_sha256` is the hash of the joined parts.
Metric code that comes in the run request counts as one file.
Its path is the path where the runner puts the file to run the metric, relative to the repository root.

Two settings of the contract each give one more part, with a fixed path. A path that starts with `/` is never a file path, so these paths are free:

- `metric_setup` in the record gives the part `/[metric] setup\0<length>\0<hash>`. `<length>` is the byte length of the command in UTF-8. `<hash>` is the SHA-256 hex of those bytes.
- A `metric` box in `boxes` gives the part `/[metric] image\0<length>\0<hash>`. `<length>` is the byte length of the box `digest` text in UTF-8, always 71. `<hash>` is the SHA-256 hex of those bytes.

These parts go into the same sorted path order as the file parts. The command below hashes files only. For a record with these parts, add them to the join yourself.

Run this in the repository root. Give the path of each metric file in the form above, for example `lib/util.py`, not `./lib/util.py`.

```sh
python3 -c 'import hashlib,os,sys; h=lambda b: hashlib.sha256(b).hexdigest(); print(h(b"".join(p+b"\0"+str(len(d)).encode()+b"\0"+h(d).encode() for p in sorted(os.fsencode(a) for a in sys.argv[1:]) for d in [open(p,"rb").read()])))' metric.py lib/util.py
```

`cases_sha256` depends on `cases_source`:

- `file`: the cases are one file in the repository at `base_commit`. The hash is of the bytes of that file.
  The documentation of the runner says which file it is.
  For the file `cases.jsonl`, use the command for one file with `< cases.jsonl` at its end.

- `request`: the cases came with the run request. The checker gets the cases from the person who ran the run.
  The hash proves that the cases are the same.
  The hash is of the compact JSON text of the cases, with sorted keys, in UTF-8.
  In Python: `json.dumps(cases, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")`.
  This Python expression defines the text, also the form of each number.
  For the cases in `cases.json`:

  ```sh
  python3 -c 'import hashlib,json,sys; print(hashlib.sha256(json.dumps(json.load(sys.stdin.buffer), sort_keys=True, separators=(",",":"), ensure_ascii=False).encode("utf-8")).hexdigest())' < cases.json
  ```

- `null`: the run has no cases.

`change_sha256` is the hash of the patch text as UTF-8 bytes.
For the patch in `change.patch`, use the command for one file with `< change.patch` at its end.

### The metric source

- `repository`: the metric files are in the repository at `base_commit`. A checker computes `metric_sha256` from a checkout of that commit.
- `request`: the metric code came with the run request. The checker gets the code from the person who ran the run. The hash proves that the code is the same.

### Check a score

1. Get the commit `base_commit`: `git checkout <base_commit>`.
2. Compute `contract_sha256`, `metric_sha256` and `cases_sha256`. Compare each one with the record.
   When `cases_sha256` is `null`, the run has no cases, and there is no cases hash to compare.
3. Get the patch text from the run result. The documentation of the runner says where the result holds it.
   Compute its hash, and compare it with `change_sha256`. Apply the patch: `git apply change.patch`.
   Then compute the hashes of step 2 again. Each hash must be the same as before the patch.
   A different hash shows that the patch changed the contract, a metric file or the cases file.
   Then the record does not prove the score: stop.
   When `change_sha256` is `null`, the run made no change: skip this step.
4. Run the metric on the cases that give the final score.
   For each case, get the output of the changed program for the case (see "Run call").
   Then make the metric input from the case and that output, and start the metric (see "Metric call").
   The contract `ascent.toml` names the command of the metric and the commands of the program.
   The standard does not fix these cases, or how the case scores combine into one score. The documentation of the runner says both.
   Skynet, for example, uses the mean of the scores of the held-out cases (the positions in `split.held_out`).
5. Compare the score with `final_score`.
   When `final_score` is `null`, the run gave no final score, and there is no score to compare.

### The schema

The JSON Schema (draft 2020-12) of the record is in the package: `openascent/record.schema.json`. Load it like this:

```python
import json
from importlib.resources import files

schema = json.loads((files("openascent") / "record.schema.json").read_text(encoding="utf-8"))
```

The package does not validate records. It has no dependency for that. Use a JSON Schema validator, for example `jsonschema`.

## Install

Install from PyPI, with a pinned version:

```sh
pip install openascent==0.5.0
```

Or install from the repository, at a release tag:

```sh
pip install git+https://github.com/Skynet-ml/openascent@<tag>
```

The package needs Python 3.11 or later and has no runtime dependency. Releases before 0.4.1 need Python 3.12 or later.

## Supported platforms

Linux and macOS (POSIX). Windows is not supported.

## License

Apache-2.0. See `LICENSE`.

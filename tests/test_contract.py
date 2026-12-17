"""Tests for reading a repository's ascent.toml and the environment its run gets."""

from __future__ import annotations

import io
import pickle
import re
import tarfile
import time
from dataclasses import replace
from pathlib import Path

import pytest

from openascent.contract import (
    CONSTRAINTS_FILE,
    ERROR,
    ConstraintsError,
    Diagnostic,
    McpServer,
    MetricSpec,
    RepoConstraints,
    RoleEnvironment,
    RunnerLimits,
    ServiceSpec,
    TargetStage,
    _header_parts,
    _inside,
    _service_url,
    _with_lines,
    effective_environment,
    instructions_brief,
    parse_constraints,
    read_constraints,
    scorer_only_paths,
)

_CFCA = b"""
version = 1
instructions = "docs/intent.md"

[paths]
editable = ["bot/geocode"]
protected = ["bot/geocode/eval", "data/labels.csv"]

[setup]
command = "pip install -r requirements.txt"
"""
# The metric scores only what a [run] or a target stage gives it, so a contract needs one (SKY-761).
_RUN = b'\n[run]\nentry = "run.py:main"\n'
_INTENT = (
    b"Return the coordinates of the place the sender most likely means.\n"
    b"Keep the reply format unchanged.\n"
)


def _archive(
    tmp_path: Path,
    files: dict[str, bytes],
    *,
    link: str | None = None,
    link_name: str = CONSTRAINTS_FILE,
) -> Path:
    """Pack files the way the parent ships a fetched tree.

    Args:
        tmp_path: Scratch folder.
        files: Root-relative path to bytes.
        link: When set, a symbolic link named ``link_name`` pointing here.
        link_name: The path of the link; ``ascent.toml`` unless a test links another file.

    Returns:
        The archive.
    """
    archive = tmp_path / "tree.tgz"
    with tarfile.open(archive, "w:gz") as packed:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            packed.addfile(info, io.BytesIO(data))
        if link is not None:
            info = tarfile.TarInfo(link_name)
            info.type, info.linkname = tarfile.SYMTYPE, link
            packed.addfile(info)
    return archive


def _read(
    tmp_path: Path, raw: bytes, files: dict[str, bytes] | None = None
) -> RepoConstraints | None:
    """Read ``raw`` as the constraints file of a snapshot that also holds ``files``.

    Args:
        tmp_path: Scratch folder.
        raw: The ascent.toml bytes.
        files: Other files, keyed by root-relative path.

    Returns:
        What :func:`read_constraints` returns.
    """
    return read_constraints(_archive(tmp_path, {CONSTRAINTS_FILE: raw, **(files or {})}))


def test_a_repository_without_the_file_keeps_the_approved_settings(tmp_path: Path) -> None:
    """No file keeps the approved paths and setup, and the file name stays protected."""
    assert read_constraints(_archive(tmp_path, {"src/app.py": b"x = 1\n"})) is None

    environment = effective_environment(None, approved_editable=["src"], approved_setup=None)

    assert environment.editable_paths == ("src",)
    assert environment.protected_paths == (CONSTRAINTS_FILE,)
    assert environment.setup_command is None


# The file name before SKY-746, built from parts so the tree holds no retired name.
_RETIRED_FILE = "optimize" + ".toml"


def test_a_repository_with_only_the_retired_file_has_no_contract(tmp_path: Path) -> None:
    """The parser reads only ascent.toml, so only the old file means no contract (SKY-746)."""
    assert CONSTRAINTS_FILE == "ascent.toml"
    archive = _archive(tmp_path, {_RETIRED_FILE: _CFCA + _RUN, "docs/intent.md": _INTENT})

    assert read_constraints(archive) is None


def test_a_repository_with_both_files_uses_ascent_toml(tmp_path: Path) -> None:
    """With both names present, the run reads ascent.toml and ignores the old file (SKY-746)."""
    retired = b'version = 1\n[paths]\neditable = ["old"]\n[run]\nentry = "old.py:main"\n'
    archive = _archive(
        tmp_path,
        {CONSTRAINTS_FILE: _CFCA + _RUN, _RETIRED_FILE: retired, "docs/intent.md": _INTENT},
    )

    constraints = read_constraints(archive)

    assert constraints is not None
    assert constraints.editable_paths == ("bot/geocode",)


def test_the_file_narrows_paths_protects_files_and_proposes_setup(tmp_path: Path) -> None:
    """A valid file narrows editable paths, adds protected ones and fills in missing setup."""
    constraints = read_constraints(
        _archive(
            tmp_path, {CONSTRAINTS_FILE: _CFCA + _RUN, "bot/app.py": b"", "docs/intent.md": _INTENT}
        )
    )
    assert constraints is not None

    environment = effective_environment(constraints, approved_editable=["bot"], approved_setup=None)

    assert environment.editable_paths == ("bot/geocode",)
    assert environment.protected_paths == (
        CONSTRAINTS_FILE,
        "docs/intent.md",
        "bot/geocode/eval",
        "data/labels.csv",
    )
    assert environment.setup_command == "pip install -r requirements.txt"
    record = environment.record(
        repository="cfca/bot",
        commit="a" * 40,
        readonly_paths=["vendor"],
        secret_names={"GEO_KEY": "v"},
    )
    assert record["constraints_file"] == {"path": CONSTRAINTS_FILE, "sha256": constraints.sha256}
    assert record["secret_names"] == ["GEO_KEY"]
    assert record["services"] == []
    assert record["instructions"] == {"path": "docs/intent.md", "intent": _INTENT.decode().strip()}
    brief = instructions_brief(environment, (CONSTRAINTS_FILE, "bot/geocode/eval"))
    assert "`data/labels.csv`" in brief
    assert CONSTRAINTS_FILE not in brief
    assert "bot/geocode/eval" not in brief
    assert "Some repository files are hidden from you." in brief
    assert "Guidance from `docs/intent.md` (not enforced" in brief
    assert "Keep the reply format unchanged." in brief


def test_the_approved_setup_command_wins_and_says_so() -> None:
    """A run's own setup command is kept, with a note that the file's proposal was not used."""
    constraints = parse_constraints(_CFCA + _RUN)

    environment = effective_environment(
        constraints, approved_editable=["."], approved_setup="uv sync"
    )

    assert environment.setup_command == "uv sync"
    assert environment.notes == (
        f"The run's own setup command replaces the one in {CONSTRAINTS_FILE}.",
    )


_OWN_PROPOSER = (
    b'version = 1\n[run]\nentry = "run.py:main"\n[proposer]\nsetup = ["npm", "ci"]\n'
    b'entry = ["node", "my agent.js"]\n'
)


def test_the_snapshot_holds_the_proposer_entry_and_setup(tmp_path: Path) -> None:
    """``[proposer] entry`` and ``setup`` are read as command lists (SKY-753).

    Args:
        tmp_path: Folder for the packed snapshot.
    """
    constraints = _read(tmp_path, _OWN_PROPOSER)
    assert constraints is not None

    assert constraints.proposer_entry == ("node", "my agent.js")
    assert constraints.proposer_setup == ("npm", "ci")


def test_a_contract_without_the_proposer_keys_keeps_the_runners_own_agent() -> None:
    """With no ``entry``, nothing changes: no command and no note."""
    environment = effective_environment(
        parse_constraints(_CFCA + _RUN), approved_editable=["."], approved_setup=None
    )

    assert environment.constraints is not None
    assert environment.constraints.proposer_entry is None
    assert environment.proposer_entry is None
    assert environment.proposer_setup is None
    assert environment.notes == ()


def test_the_file_proposer_applies_when_the_run_names_none() -> None:
    """A run with no proposer of its own uses the file's command, and its record names it."""
    environment = effective_environment(
        parse_constraints(_OWN_PROPOSER), approved_editable=["."], approved_setup=None
    )

    assert environment.proposer_entry == ("node", "my agent.js")
    assert environment.proposer_setup == ("npm", "ci")
    assert environment.notes == (
        "The run uses the proposer command in the contract file: node 'my agent.js'",
    )
    record = environment.record(repository="o/r", commit="c", readonly_paths=(), secret_names=())
    assert (record["proposer_entry"], record["proposer_setup"]) == (
        ["node", "my agent.js"],
        ["npm", "ci"],
    )


def test_the_runs_own_proposer_wins_and_says_so() -> None:
    """A run that names its proposer keeps it, with the same kind of note as ``[setup] command``."""
    environment = effective_environment(
        parse_constraints(_OWN_PROPOSER),
        approved_editable=["."],
        approved_setup=None,
        approved_proposer=True,
    )

    assert environment.proposer_entry is None
    assert environment.proposer_setup is None
    assert environment.notes == ("The run's own proposer replaces the one in the contract file.",)
    record = environment.record(repository="o/r", commit="c", readonly_paths=(), secret_names=())
    assert "proposer_setup" not in record


@pytest.mark.parametrize("key", ["entry", "setup"])
@pytest.mark.parametrize("value", ['"node agent.js"', "[]", '[""]', '["node", 1]', "1"])
def test_a_proposer_command_that_is_not_a_list_of_strings_fails(key: str, value: str) -> None:
    """Every other form fails with one error that names the key.

    Args:
        key: The ``[proposer]`` key under test.
        value: A TOML value that is not a command list.
    """
    entry = "" if key == "entry" else 'entry = ["node", "agent.js"]\n'
    raw = f"version = 1\n[proposer]\n{entry}{key} = {value}\n".encode()

    with pytest.raises(
        ConstraintsError, match=rf"\[proposer\] {key} must be a command list"
    ) as caught:
        parse_constraints(raw)
    assert caught.value.section == "proposer"
    assert caught.value.key == key


@pytest.mark.parametrize("key", ["entry", "setup"])
@pytest.mark.parametrize(
    "part",
    [
        r'"agent\u0000.js"',
        r'"agent.js\n"',
        r'"\u001fagent.js"',
        r'"agent\u007f.js"',
        r'"agent\u0080.js"',
        r'"agent\u0085.js"',
        r'"agent\u009f.js"',
        r'"agent\u061c.js"',
        r'"agent\u200e.js"',
        r'"agent\u200f.js"',
        r'"agent\u202a.js"',
        r'"agent\u202e.js"',
        r'"agent\u2066.js"',
        r'"agent\u2069.js"',
    ],
)
def test_a_proposer_command_with_a_control_character_fails(key: str, part: str) -> None:
    """A NUL, C1 or bidi control fails the setup check, not ``Popen`` later (SKY-753).

    A bidi control can make a shown command differ from the one that runs.

    Args:
        key: The ``[proposer]`` key under test.
        part: A TOML string with a control character.
    """
    entry = "" if key == "entry" else 'entry = ["node", "agent.js"]\n'
    raw = (
        f'version = 1\n[run]\nentry = "run.py:main"\n[proposer]\n{entry}{key} = ["node", {part}]\n'
    ).encode()

    with pytest.raises(
        ConstraintsError, match=rf"\[proposer\] {key} must be a command list"
    ) as caught:
        parse_constraints(raw)
    assert (caught.value.section, caught.value.key) == ("proposer", key)


@pytest.mark.parametrize(
    "name", ["\u05e9\u05dc\u05d5\u05dd\u200c.js", "\U0001f468\u200d\U0001f4bb.js"]
)
def test_a_proposer_entry_with_a_zwnj_or_zwj_is_kept_exactly(name: str) -> None:
    """A ZWNJ or ZWJ is part of real file names, so the setup check keeps it (SKY-753).

    Args:
        name: A Hebrew file name with a ZWNJ, or an emoji file name with a ZWJ.
    """
    raw = (
        f'version = 1\n[run]\nentry = "run.py:main"\n[proposer]\nentry = ["node", "{name}"]\n'
    ).encode()

    assert parse_constraints(raw).proposer_entry == ("node", name)


@pytest.mark.parametrize(
    "char",
    [
        "\u0020",
        "\u007e",
        "\u00a0",
        "\u061b",
        "\u061d",
        "\u2010",
        "\u2029",
        "\u202f",
        "\u2065",
        "\u206a",
    ],
)
def test_a_proposer_entry_with_a_character_next_to_a_refused_range_is_kept(char: str) -> None:
    """The refused ranges end where the controls end, so each neighbor character is kept (SKY-753).

    Args:
        char: The character just before or just after a refused range.
    """
    name = f"agent{char}.js"
    raw = (
        f'version = 1\n[run]\nentry = "run.py:main"\n[proposer]\nentry = ["node", "{name}"]\n'
    ).encode()

    assert parse_constraints(raw).proposer_entry == ("node", name)


@pytest.mark.parametrize("key", ["entry", "setup"])
@pytest.mark.parametrize("token", ["__ASCENT_MODEL_KEY__", "__APP_API_KEY__", "__SKYNET_API_KEY__"])
def test_a_proposer_command_that_names_a_key_token_fails(key: str, token: str) -> None:
    """The setup check refuses a key token that the bridge would fill into the command text.

    Args:
        key: The ``[proposer]`` key under test.
        token: A gateway key token.
    """
    entry = "" if key == "entry" else 'entry = ["node", "agent.js"]\n'
    raw = (
        f'version = 1\n[run]\nentry = "run.py:main"\n[proposer]\n{entry}{key} = ["node",'
        f' "--key={token}"]\n'
    ).encode()

    with pytest.raises(
        ConstraintsError, match=rf"\[proposer\] {key} cannot contain {token}"
    ) as caught:
        parse_constraints(raw)
    assert (caught.value.section, caught.value.key) == ("proposer", key)
    assert "ASCENT_MODEL_KEY environment variable" in str(caught.value)


def test_the_entry_script_is_protected_when_the_file_proposer_applies(tmp_path: Path) -> None:
    """A version cannot rewrite the proposer script, like ``ascent.toml`` (SKY-753).

    Args:
        tmp_path: Folder for the packed snapshot.
    """
    constraints = _read(
        tmp_path,
        b'version = 1\n[run]\nentry = "run.py:main"\n[proposer]\nentry = ["node", "./agent/run.js",'
        b' "--fast"]\n',
        {"agent/run.js": b"// agent", "src/app.js": b"// app"},
    )
    assert constraints is not None

    environment = effective_environment(constraints, approved_editable=["."], approved_setup=None)
    replaced = effective_environment(
        constraints, approved_editable=["."], approved_setup=None, approved_proposer=True
    )

    assert constraints.proposer_command_files == ("agent/run.js",)
    assert environment.protected_paths == (CONSTRAINTS_FILE, "agent/run.js")
    assert _inside("agent/run.js", environment.protected_paths)
    assert environment.record(repository="o/r", commit="c", readonly_paths=(), secret_names=())[
        "proposer_entry"
    ] == [
        "node",
        "./agent/run.js",
        "--fast",
    ]
    assert replaced.protected_paths == (CONSTRAINTS_FILE,)
    assert "proposer_entry" not in replaced.record(
        repository="o/r", commit="c", readonly_paths=(), secret_names=()
    )


@pytest.mark.parametrize(
    ("key", "command", "files", "link", "link_name", "through"),
    [
        (
            "entry",
            '["node", "agent/run.js"]',
            {"agent/real.js": b"// agent"},
            "real.js",
            "agent/run.js",
            "agent/run.js",
        ),
        (
            "entry",
            '["node", "agent/run.js"]',
            {"tools/agent/run.js": b"// agent"},
            "tools/agent",
            "agent",
            "agent",
        ),
        (
            "setup",
            '["sh", "./agent/setup.sh"]',
            {"tools/agent/setup.sh": b"#"},
            "tools/agent",
            "agent",
            "agent",
        ),
    ],
    ids=["linked-file", "linked-folder", "setup-in-linked-folder"],
)
def test_a_command_path_through_a_tracked_link_is_refused(
    tmp_path: Path,
    key: str,
    command: str,
    files: dict[str, bytes],
    link: str,
    link_name: str,
    through: str,
) -> None:
    """A link would leave the proposer's real code open, as protection matches paths (SKY-753).

    Args:
        tmp_path: Folder for the packed snapshot.
        key: The ``[proposer]`` key that names the path.
        command: The TOML command list.
        files: The real files of the snapshot.
        link: Where the link points.
        link_name: The path of the link.
        through: The link the error names.
    """
    entry = "" if key == "entry" else 'entry = ["node", "main.js"]\n'
    raw = (
        f'version = 1\n[run]\nentry = "run.py:main"\n[proposer]\n{entry}{key} = {command}\n'
    ).encode()
    archive = _archive(tmp_path, {CONSTRAINTS_FILE: raw, **files}, link=link, link_name=link_name)

    with pytest.raises(ConstraintsError, match=f"symbolic link '{through}'") as caught:
        read_constraints(archive)

    assert (caught.value.section, caught.value.key) == ("proposer", key)


@pytest.mark.parametrize(
    ("key", "link_name"),
    [("entry", "agent/lib.js"), ("setup", "agent/lib/deep/util.js")],
    ids=["top", "nested"],
)
def test_a_named_folder_that_holds_a_tracked_link_is_refused(
    tmp_path: Path, key: str, link_name: str
) -> None:
    """A link inside a named folder would leave the file it points at open to a version (SKY-753).

    Args:
        tmp_path: Folder for the packed snapshot.
        key: The ``[proposer]`` key that names the folder.
        link_name: The path of the link inside the folder.
    """
    entry = "" if key == "entry" else 'entry = ["node", "main.js"]\n'
    raw = (
        f'version = 1\n[run]\nentry = "run.py:main"\n[proposer]\n{entry}{key} = ["npm", "start",'
        ' "--prefix", "agent"]\n'
    ).encode()
    files = {
        CONSTRAINTS_FILE: raw,
        "agent/package.json": b"{}",
        "src/lib.js": b"// lib",
        "main.js": b"//",
    }
    archive = _archive(tmp_path, files, link="../src/lib.js", link_name=link_name)

    with pytest.raises(
        ConstraintsError, match=f"folder 'agent', which holds the symbolic link '{link_name}'"
    ) as caught:
        read_constraints(archive)

    assert (caught.value.section, caught.value.key) == ("proposer", key)


def test_a_link_outside_the_named_folder_is_allowed(tmp_path: Path) -> None:
    """Only links inside the named folder matter; ``agent-tools`` is not inside ``agent`` (SKY-753).

    Args:
        tmp_path: Folder for the packed snapshot.
    """
    raw = (
        b'version = 1\n[run]\nentry = "run.py:main"\n[proposer]\n'
        b'entry = ["npm", "start", "--prefix", "agent"]\n'
    )
    files = {CONSTRAINTS_FILE: raw, "agent/package.json": b"{}", "src/lib.js": b"// lib"}
    archive = _archive(tmp_path, files, link="../src/lib.js", link_name="agent-tools/lib.js")

    constraints = read_constraints(archive)

    assert constraints is not None
    assert constraints.proposer_command_files == ("agent",)


def test_a_folder_that_the_setup_names_is_protected_with_everything_in_it(tmp_path: Path) -> None:
    """``npm ci --prefix agent`` protects the folder, not the root or a path outside (SKY-753).

    Args:
        tmp_path: Folder for the packed snapshot.
    """
    constraints = _read(
        tmp_path,
        b'version = 1\n[run]\nentry = "run.py:main"\n[proposer]\nentry = ["node",'
        b' "agent/bin/run.js"]\n'
        b'setup = ["npm", "ci", "--prefix", "./agent/", ".", "..", "../agent", "src/app",'
        b' "missing"]\n',
        {"agent/bin/run.js": b"// agent", "agent/package.json": b"{}", "src/app.js": b"// app"},
    )
    assert constraints is not None

    environment = effective_environment(constraints, approved_editable=["."], approved_setup=None)

    assert constraints.proposer_command_files == ("agent/bin/run.js", "agent")
    assert _inside("agent/package.json", environment.protected_paths)


def test_the_setup_script_is_protected_when_the_file_proposer_applies(tmp_path: Path) -> None:
    """A version cannot rewrite the script that ``[proposer] setup`` runs before the first session.

    Args:
        tmp_path: Folder for the packed snapshot.
    """
    constraints = _read(
        tmp_path,
        b'version = 1\n[run]\nentry = "run.py:main"\n'
        b'[proposer]\nsetup = ["sh", "scripts/setup.sh"]\nentry = ["node", "agent/run.js"]\n',
        {"agent/run.js": b"// agent", "scripts/setup.sh": b"npm ci\n"},
    )
    assert constraints is not None

    environment = effective_environment(constraints, approved_editable=["."], approved_setup=None)
    replaced = effective_environment(
        constraints, approved_editable=["."], approved_setup=None, approved_proposer=True
    )

    assert environment.protected_paths == (CONSTRAINTS_FILE, "agent/run.js", "scripts/setup.sh")
    assert _inside("scripts/setup.sh", environment.protected_paths)
    assert replaced.protected_paths == (CONSTRAINTS_FILE,)


def test_an_editable_path_that_only_the_proposer_command_protects_names_the_command_files(
    tmp_path: Path,
) -> None:
    """The error blames ``[proposer] entry`` and its files, not ``[paths] protected`` (SKY-753).

    Args:
        tmp_path: Folder for the packed snapshot.
    """
    constraints = _read(
        tmp_path,
        b'version = 1\n[run]\nentry = "run.py:main"\n[proposer]\nentry = ["node",'
        b' "agent/run.js"]\n',
        {"agent/run.js": b"// agent"},
    )
    assert constraints is not None

    with pytest.raises(
        ConstraintsError, match=r"the files that \[proposer\] entry and setup name \(agent/run.js\)"
    ) as caught:
        effective_environment(constraints, approved_editable=["agent/run.js"], approved_setup=None)

    assert (caught.value.section, caught.value.key) == ("proposer", "entry")
    with pytest.raises(ConstraintsError, match=r"outside \[paths\] protected editable"):
        effective_environment(constraints, approved_editable=["ascent.toml"], approved_setup=None)


def test_a_proposer_setup_without_entry_fails() -> None:
    """``setup`` only prepares the file's own command, so it needs ``entry``."""
    with pytest.raises(
        ConstraintsError, match=r"\[proposer\] setup needs \[proposer\] entry"
    ) as caught:
        parse_constraints(b'version = 1\n[proposer]\nsetup = ["npm", "ci"]\n')
    assert caught.value.key == "setup"


def test_the_file_cannot_widen_the_approved_editable_paths() -> None:
    """Asking to edit outside the approved paths fails with the path and the way to fix it."""
    constraints = parse_constraints(
        b'version = 1\n[run]\nentry = "run.py:main"\n[paths]\neditable = ["bot", "eval"]\n'
    )

    with pytest.raises(
        ConstraintsError, match="'eval' editable, which is outside the approved editable paths"
    ):
        effective_environment(constraints, approved_editable=["bot"], approved_setup=None)


@pytest.mark.parametrize(
    ("raw", "approved"),
    [
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[paths]\neditable ='
            b' ["bot/geocode"]\nprotected = ["bot"]\n',
            ["bot"],
        ),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[paths]\nprotected = ["bot"]\n',
            ["bot/geocode"],
        ),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[paths]\neditable = ["ascent.toml"]\n',
            ["."],
        ),
    ],
)
def test_a_file_that_protects_every_editable_path_fails_the_setup_check(
    raw: bytes, approved: list[str]
) -> None:
    """A run where every edit would be refused as protected fails before it spends its budget."""
    constraints = parse_constraints(raw)

    with pytest.raises(ConstraintsError, match="protects every editable path"):
        effective_environment(constraints, approved_editable=approved, approved_setup=None)


def test_a_run_without_the_file_that_can_only_edit_the_file_fails_the_setup_check() -> None:
    """The constraints file is protected when absent, so approving only it leaves nothing."""
    with pytest.raises(
        ConstraintsError, match="is always protected, so the approved editable paths"
    ):
        effective_environment(None, approved_editable=["ascent.toml"], approved_setup=None)


def test_a_file_that_protects_part_of_an_editable_path_still_runs() -> None:
    """Protecting a file inside an editable folder leaves the rest of the folder editable."""
    constraints = parse_constraints(
        b'version = 1\n[run]\nentry = "run.py:main"\n[paths]\nprotected = ["bot/labels.csv"]\n'
    )

    environment = effective_environment(constraints, approved_editable=["bot"], approved_setup=None)

    assert environment.editable_paths == ("bot",)


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[services]\ngeocoder = ["search"]\n',
            "cannot grant services",
        ),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[network]\nallow = true\n',
            r"\[network\] is not a supported section",
        ),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[paths]\nwritable = []\n',
            r"\[paths\] writable is not a supported setting",
        ),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[paths]\nprotected = ["."]\n',
            "cannot protect the whole repository",
        ),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[paths]\neditable = []\n',
            r"\[paths\] editable is empty",
        ),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[paths]\neditable = ["../outside"]\n',
            "must be relative and stay inside",
        ),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[paths]\nprotected = [".git/hooks"]\n',
            "cannot name the .git folder",
        ),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[paths]\nprotected = ["data/*.csv"]\n',
            "looks like a pattern",
        ),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[paths]\neditable = ["bot/[ab]"]\n',
            "looks like a pattern",
        ),
        (b"version = 2\n", "version 2 is not supported"),
        (b'version = 1\n[run]\nentry = "run.py:main"\n[paths\n', "is not valid TOML"),
        (b'version = 1\npaths = 1\n[run]\nentry = "run.py:main"\n', r"must be a \[paths\] table"),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[setup]\ncommand = ""\n',
            r"\[setup\] command must be text",
        ),
    ],
)
def test_unsupported_or_malformed_settings_fail_with_a_reason(raw: bytes, message: str) -> None:
    """Every rule the runtime cannot honor is refused rather than dropped."""
    with pytest.raises(ConstraintsError, match=message):
        parse_constraints(raw)


def test_a_linked_constraints_file_is_refused(tmp_path: Path) -> None:
    """A symbolic link could point the rules anywhere, so only a regular file counts."""
    with pytest.raises(ConstraintsError, match="must be a regular file"):
        read_constraints(_archive(tmp_path, {"real.toml": b""}, link="real.toml"))


def test_an_oversized_file_is_refused() -> None:
    """The file is read into memory and into the agent's brief, so its size is capped."""
    with pytest.raises(ConstraintsError, match="larger than 64 KiB"):
        parse_constraints(b"#" * (64 * 1024 + 1))


_RULES = b'version = 1\n[run]\nentry = "run.py:main"\n[proposer]\nillegal = "docs/rules.md"\n'
_RULE_FILE = b"""# Rules for this repository

- Do not hardcode answers
  for dataset cases.
- Do not call an outside geocoding service.
"""


def test_plain_language_rules_are_numbered_recorded_and_put_in_the_brief(tmp_path: Path) -> None:
    """Each rule bullet reaches the agent at the start, numbered, and is saved with the run."""
    constraints = _read(tmp_path, _RULES, {"docs/rules.md": _RULE_FILE})
    assert constraints is not None

    environment = effective_environment(constraints, approved_editable=["bot"], approved_setup=None)

    assert environment.rules == (
        "Do not hardcode answers for dataset cases.",
        "Do not call an outside geocoding service.",
    )
    assert constraints.proposer.illegal == environment.rules
    record = environment.record(
        repository="cfca/bot", commit="a" * 40, readonly_paths=[], secret_names=[]
    )
    assert record["rules"] == list(environment.rules)
    assert record["instructions"] is None
    brief = instructions_brief(environment, (CONSTRAINTS_FILE,))
    assert "Rule 1: Do not hardcode answers for dataset cases." in brief
    assert "Rule 2: Do not call an outside geocoding service." in brief
    assert "score of 0" not in brief
    assert "is not scored" in brief


def test_a_file_without_rules_records_an_empty_list() -> None:
    """Runs without rules record none, so a resumed run that adds rules is detected."""
    environment = effective_environment(None, approved_editable=["src"], approved_setup=None)

    assert environment.rules == ()
    assert (
        environment.record(repository="o/r", commit="a" * 40, readonly_paths=[], secret_names=[])[
            "rules"
        ]
        == []
    )


@pytest.mark.parametrize(
    ("raw", "outcome"),
    [
        (None, {"target": None, "require": {}, "direction": "maximize"}),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n',
            {"target": None, "require": {}, "direction": "maximize"},
        ),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[outcome]\ntarget ='
            b" 0.9\n[outcome.require]\nlatency = 0.5\n",
            {"target": 0.9, "require": {"latency": 0.5}, "direction": "maximize"},
        ),
        (
            b'version = 1\n[metric]\ndirection = "minimize"\n[run]\nentry ='
            b' "run.py:main"\n[outcome]\ntarget = 0.2\n',
            {"target": 0.2, "require": {}, "direction": "minimize"},
        ),
        (
            b'version = 1\n[metric.scores]\ncost_usd = "minimize"\n[run]\nentry = "run.py:main"\n'
            b"[outcome.require]\ncost_usd = 0.05\n",
            {
                "target": None,
                "require": {"cost_usd": 0.05},
                "direction": "maximize",
                "scores": {"cost_usd": "minimize"},
            },
        ),
    ],
)
def test_the_record_holds_the_outcome(raw: bytes | None, outcome: dict[str, object]) -> None:
    """Each new run records the file's target, limits and score directions.

    A file without them records none.
    """
    constraints = None if raw is None else parse_constraints(raw)
    environment = effective_environment(constraints, approved_editable=["."], approved_setup=None)

    record = environment.record(
        repository="o/r", commit="a" * 40, readonly_paths=[], secret_names=[]
    )

    assert record["outcome"] == outcome


def test_parsing_alone_keeps_the_paths_and_leaves_the_text_empty() -> None:
    """parse_constraints reads only the toml (E48).

    read_constraints fills the text from the same snapshot.
    """
    constraints = parse_constraints(_CFCA + _RULES.removeprefix(b"version = 1\n"))

    assert (constraints.instructions_file, constraints.proposer.illegal_file) == (
        "docs/intent.md",
        "docs/rules.md",
    )
    assert (constraints.intent, constraints.rules, constraints.proposer.illegal) == (None, (), ())
    assert constraints.rule_files == ("docs/intent.md", "docs/rules.md")


@pytest.mark.parametrize(
    ("text", "rules"),
    [
        (b"- one\n- two\n", ("one", "two")),
        (b"* one\n+ two\n-\tthree\n", ("one", "two", "three")),
        (b"Intro? no\n", None),
        (
            b"# Title\n\n- one\n  more of one\n\n  still one\n## Next\n- two\nlazy two\n",
            ("one more of one still one", "two lazy two"),
        ),
        (b"\xef\xbb\xbf- one\n", ("one",)),
        (b"- Do not X.\n#1 Do not hardcode answers.\n", ("Do not X. #1 Do not hardcode answers.",)),
        (b"- Do not X.\n#hashtag text\n", ("Do not X. #hashtag text",)),
        (b"#\n###### Deep\n- one\n", ("one",)),
        (b"- one\r\n- two\r\n", ("one", "two")),
    ],
)
def test_each_top_level_bullet_is_one_rule(
    tmp_path: Path, text: bytes, rules: tuple[str, ...] | None
) -> None:
    """Indented and following lines continue a bullet; headings and blank lines split them.

    A leading byte-order mark is dropped. A ``#`` line that
    is not a heading is text, so it continues a bullet.
    """
    if rules is None:
        with pytest.raises(
            ConstraintsError,
            match=r"line 1 of 'docs/rules\.md' .* is not part of a top-level bullet",
        ):
            _read(tmp_path, _RULES, {"docs/rules.md": text})
        return
    constraints = _read(tmp_path, _RULES, {"docs/rules.md": text})

    assert constraints is not None
    assert constraints.rules == rules


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (b"", r"\[proposer\] illegal names 'docs/rules\.md', which holds no rules"),
        (b"# Only a heading\n\n", r"which holds no rules"),
        (
            b"- one\n\nA paragraph after a blank line.\n",
            r"line 3 of 'docs/rules\.md' .* not part of a top-level bullet",
        ),
        (
            b"#1 Do not hardcode answers.\n- one\n",
            r"line 1 of 'docs/rules\.md' .* not part of a top-level bullet",
        ),
        (
            b"- one\n\n#hashtag text\n",
            r"line 3 of 'docs/rules\.md' .* not part of a top-level bullet",
        ),
        (
            b"####### Too deep\n- one\n",
            r"line 1 of 'docs/rules\.md' .* not part of a top-level bullet",
        ),
        (b"- one\n-\n", r"rule 2 in 'docs/rules\.md' .* must be text of 1 to 500 characters"),
        (
            b"- " + b"x" * 501 + b"\n",
            r"rule 1 in 'docs/rules\.md' .* must be text of 1 to 500 characters",
        ),
        (b"- x\n" * 51, r"holds 51 rules; the most is 50"),
        (b"- x" + b" " * (32 * 1024), r"which is larger than 32 KiB"),
        (b"- caf\xe9\n", r"which is not UTF-8 text"),
    ],
)
def test_a_bad_rule_file_fails_with_a_reason(tmp_path: Path, text: bytes, message: str) -> None:
    """An empty, oversized or unreadable rule file, or text outside a bullet, fails the check."""
    with pytest.raises(ConstraintsError, match=message):
        _read(tmp_path, _RULES, {"docs/rules.md": text})


def test_a_missing_rule_or_instructions_file_fails_with_a_reason(tmp_path: Path) -> None:
    """A path that names no file in the snapshot fails the setup check and names the setting."""
    with pytest.raises(
        ConstraintsError, match=r"\[proposer\] illegal names 'docs/rules\.md', but .* no such file"
    ):
        _read(tmp_path, _RULES, {"docs/other.md": _RULE_FILE})
    with pytest.raises(
        ConstraintsError, match=r"instructions names 'docs/intent\.md', but .* no such file"
    ):
        _read(tmp_path, _CFCA + _RUN)


def test_a_linked_or_folder_rule_file_is_refused(tmp_path: Path) -> None:
    """A link could point the rules anywhere, so only a regular file counts."""
    linked = _archive(
        tmp_path,
        {CONSTRAINTS_FILE: _RULES, "real.md": _RULE_FILE},
        link="../real.md",
        link_name="docs/rules.md",
    )
    with pytest.raises(ConstraintsError, match=r"'docs/rules\.md', which must be a regular file"):
        read_constraints(linked)
    folder = tmp_path / "folder.tgz"
    with tarfile.open(folder, "w:gz") as packed:
        raw = b'version = 1\n[run]\nentry = "run.py:main"\n[proposer]\nillegal = "docs"\n'
        info = tarfile.TarInfo(CONSTRAINTS_FILE)
        info.size = len(raw)
        packed.addfile(info, io.BytesIO(raw))
        info = tarfile.TarInfo("docs")
        info.type = tarfile.DIRTYPE
        packed.addfile(info)
    with pytest.raises(ConstraintsError, match=r"names 'docs', which must be a regular file"):
        read_constraints(folder)


def test_an_empty_or_oversized_instructions_file_fails_with_a_reason(tmp_path: Path) -> None:
    """The intent is the whole instructions file, so it must hold text and fit the agent's brief."""
    with pytest.raises(
        ConstraintsError, match=r"instructions names 'docs/intent\.md', but that file is empty"
    ):
        _read(tmp_path, _CFCA + _RUN, {"docs/intent.md": b"  \n\n"})
    with pytest.raises(ConstraintsError, match=r"'docs/intent\.md' is longer than 4000 characters"):
        _read(tmp_path, _CFCA + _RUN, {"docs/intent.md": b"x" * 4001})


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (
            b'version = 1\ninstructions = "/etc/passwd"\n',
            r"instructions must be relative and stay inside",
        ),
        (
            b'version = 1\ninstructions = "../intent.md"\n',
            r"instructions must be relative and stay inside",
        ),
        (b'version = 1\ninstructions = "."\n', r"instructions must name one file"),
        (b"version = 1\ninstructions = 3\n", r"instructions must be"),
        (
            b'version = 1\n[proposer]\nillegal = "/rules.md"\n',
            r"\[proposer\] illegal must be relative and stay inside",
        ),
        (
            b'version = 1\n[proposer]\nillegal = "docs/../../rules.md"\n',
            r"\[proposer\] illegal must be relative and stay inside",
        ),
        (b'version = 1\n[proposer]\nillegal = "."\n', r"\[proposer\] illegal must name one file"),
        (
            b'version = 1\n[proposer]\nillegal = ["Do not edit tests."]\n',
            r"\[proposer\] illegal must be the path of a markdown rule file, not the rules"
            r" themselves\. Move the rules",
        ),
        (
            b"version = 1\n[proposer]\nillegal = []\n",
            r"\[proposer\] illegal must be the path of a markdown rule file",
        ),
        (
            b'version = 1\n[run]\nentry = "a.py:f"\nillegal = ["x"]\n',
            r"\[run\] illegal must be the path of a markdown rule file",
        ),
        (
            b"version = 1\n[metric]\nillegal = []\n",
            r"\[metric\] illegal must be the path of a markdown rule file",
        ),
        (
            b'version = 1\n[target.s]\nentry = "s.py:f"\nillegal = ["x"]\n',
            r"\[target\.s\] illegal must be the path of a",
        ),
        (
            b'version = 1\n[rules]\nillegal = ["Do not hardcode answers."]\n',
            r"\[rules\] is no longer supported\. Move the rules into a markdown file",
        ),
        (b"version = 1\n[rules]\n", r"\[rules\] is no longer supported"),
        (
            b'version = 1\n[instructions]\nintent = "Be fast."\n',
            r"\[instructions\] is no longer supported\. Move the intent and invariants text"
            r" into a file",
        ),
        (
            b'version = 1\n[paths]\neditable = ["src"]\ninstructions = "docs/intent.md"\n',
            r"\[paths\] instructions is not a supported",
        ),
    ],
)
def test_bad_or_old_rule_settings_fail_with_a_reason(raw: bytes, message: str) -> None:
    """A rule path outside the repository fails (E48).

    The old inline forms say to move the text into a file.
    """
    with pytest.raises(ConstraintsError, match=message):
        parse_constraints(raw)


def test_every_rule_file_is_protected_once(tmp_path: Path) -> None:
    """The instructions file and each role's rule file are protected.

    So no version can change its own rules.
    """
    raw = _CFCA + (
        b'[proposer]\nillegal = "docs/rules.md"\n'
        b'[run]\nentry = "bot/geocode/app.py:f"\nillegal = "bot/geocode/run_rules.md"\n'
        b'[metric]\nillegal = "docs/rules.md"\n'
    )
    constraints = _read(
        tmp_path,
        raw,
        {
            "docs/intent.md": _INTENT,
            "docs/rules.md": _RULE_FILE,
            "bot/geocode/run_rules.md": b"- Do not cache answers.\n",
        },
    )
    assert constraints is not None

    environment = effective_environment(constraints, approved_editable=["bot"], approved_setup=None)

    assert environment.protected_paths == (
        CONSTRAINTS_FILE,
        "docs/intent.md",
        "docs/rules.md",
        "bot/geocode/run_rules.md",
        "bot/geocode/eval",
        "data/labels.csv",
    )
    assert constraints.run_role.illegal == ("Do not cache answers.",)
    assert constraints.metric_role.illegal == constraints.rules


def test_a_rule_file_that_is_the_only_editable_path_fails_the_setup_check(tmp_path: Path) -> None:
    """A run that can edit only its own rule file has nothing to change, so it fails early."""
    constraints = _read(tmp_path, _RULES, {"docs/rules.md": _RULE_FILE})
    assert constraints is not None

    with pytest.raises(ConstraintsError, match="protects every editable path"):
        effective_environment(constraints, approved_editable=["docs/rules.md"], approved_setup=None)


_ENVIRONMENT = b"""
version = 1

[proposer]
mcp = "tools/proposer.mcp.json"
network = ["pypi.org", "files.pythonhosted.org"]
services = ["maps"]
illegal = "docs/rules.md"

[target.planner]
entry = "agents/planner.py:plan"
mcp = "agents/planner.mcp.json"
network = []
services = ["maps"]
illegal = "agents/planner_rules.md"
vcpus = 4
timeout = 30

[target.router]
entry = ["node", "router.js"]

[services.maps]
url = "https://maps.googleapis.com/maps/api"
headers = { Authorization = "Bearer ${GOOGLE_MAPS_API_KEY}" }

[metric]
files = ["eval/metric.py", "eval/cases"]
reference = "eval/reference.json"
"""
_ENVIRONMENT_FILES = {
    CONSTRAINTS_FILE: _ENVIRONMENT,
    "docs/rules.md": b"- Do not hardcode answers.\n- Do not read the metric.\n",
    "agents/planner_rules.md": b"- Do not call a paid model.\n",
    "tools/proposer.mcp.json": b'{"mcpServers": {"files": {"url": "https://files.example.com/mcp"}}}',
    "agents/planner.mcp.json": b'{"mcpServers": {}}',
}


def test_the_environment_sections_parse_into_typed_fields(tmp_path: Path) -> None:
    """Every new key reaches the parsed object, so the runtime issues can enforce it."""
    constraints = read_constraints(_archive(tmp_path, _ENVIRONMENT_FILES))
    assert constraints is not None

    assert constraints.proposer == RoleEnvironment(
        network=("pypi.org", "files.pythonhosted.org"),
        services=("maps",),
        illegal=("Do not hardcode answers.", "Do not read the metric."),
        illegal_file="docs/rules.md",
        mcp="tools/proposer.mcp.json",
        mcp_servers=(McpServer(name="files", url="https://files.example.com/mcp"),),
    )
    assert constraints.targets == {
        "planner": TargetStage(
            entry="agents/planner.py:plan",
            mcp="agents/planner.mcp.json",
            network=(),
            services=("maps",),
            illegal=("Do not call a paid model.",),
            illegal_file="agents/planner_rules.md",
            vcpus=4,
            timeout=30.0,
        ),
        "router": TargetStage(entry=("node", "router.js")),
    }
    assert constraints.services == {
        "maps": ServiceSpec(
            secrets=("GOOGLE_MAPS_API_KEY",),
            url="https://maps.googleapis.com/maps/api",
            headers={"Authorization": "Bearer ${GOOGLE_MAPS_API_KEY}"},
        )
    }
    assert constraints.metric == MetricSpec(
        files=("eval/metric.py", "eval/cases"),
        exploits=".optimize/exploits",
        reference="eval/reference.json",
    )


def test_the_proposer_rule_file_feeds_the_judges(tmp_path: Path) -> None:
    """The judges enforce the [proposer] rule file; a target's rule file stays with its stage."""
    constraints = read_constraints(_archive(tmp_path, _ENVIRONMENT_FILES))
    assert constraints is not None

    assert constraints.rules == ("Do not hardcode answers.", "Do not read the metric.")
    environment = effective_environment(
        constraints, approved_editable=["agents"], approved_setup=None
    )
    assert environment.rules == constraints.rules
    assert "agents/planner_rules.md" in environment.protected_paths


def test_a_file_without_new_sections_gets_empty_defaults(tmp_path: Path) -> None:
    """A file with only paths, setup, instructions and rules gets empty other sections."""
    constraints = _read(
        tmp_path,
        _CFCA + _RULES.removeprefix(b"version = 1\n"),
        {"docs/intent.md": _INTENT, "docs/rules.md": _RULE_FILE},
    )
    assert constraints is not None

    assert constraints.proposer == RoleEnvironment(
        illegal=constraints.rules, illegal_file="docs/rules.md"
    )
    assert constraints.proposer.network is None
    assert constraints.targets == {}
    assert constraints.services == {}
    assert constraints.metric == MetricSpec()
    assert constraints.metric.exploits == ".optimize/exploits"


def test_an_empty_network_list_means_offline_and_a_missing_one_keeps_the_default() -> None:
    """``network = []`` is offline; no key keeps the role's default.

    The default is open for the proposer and relay for a target.
    """
    offline = parse_constraints(
        b'version = 1\n[run]\nentry = "run.py:main"\n[proposer]\nnetwork = []\n'
    )
    default = parse_constraints(
        b'version = 1\n[run]\nentry = "run.py:main"\n[proposer]\nservices = []\n'
    )

    assert offline.proposer.network == ()
    assert default.proposer.network is None


def test_a_metric_with_no_run_and_no_target_fails_the_setup_check() -> None:
    """A metric with no run and no target fails the setup check.

    The metric box holds no repository files, so it would score every version alike.
    """
    with pytest.raises(ConstraintsError, match=r"\[metric\] has nothing to judge"):
        parse_constraints(b'version = 1\n[metric]\nfiles = ["eval"]\n')

    assert parse_constraints(
        b'version = 1\n[metric]\nfiles = ["eval"]\n[run]\nentry = "src/app.py:run"\n'
    ).run_entry
    assert parse_constraints(
        b'version = 1\n[metric]\nfiles = ["eval"]\n[target.solver]\nentry = "solver.py:solve"\n'
    ).targets


def test_a_contract_with_no_metric_no_run_and_no_target_fails_the_setup_check() -> None:
    """A file with no [metric] still needs a [run] or a stage.

    The metric code can come with the run request.
    """
    with pytest.raises(
        ConstraintsError, match=r"Add a \[run\] section or a \[target\.<name>\] stage"
    ) as caught:
        parse_constraints(b'version = 1\n[paths]\neditable = ["src"]\n')

    assert "[metric]" not in str(caught.value)
    assert parse_constraints(
        b'version = 1\n[paths]\neditable = ["src"]\n[run]\nentry = "src/app.py:run"\n'
    ).run_entry


def test_a_started_run_with_no_run_and_no_target_fails_the_setup_check() -> None:
    """A started run is lenient only on ``version`` (SKY-761).

    Resumed runs get no exemption from the [run] rule.
    """
    with pytest.raises(
        ConstraintsError, match=r"Add a \[run\] section or a \[target\.<name>\] stage"
    ):
        parse_constraints(b'[paths]\neditable = ["src"]\n', require_version=False)


def test_a_file_with_no_target_parses() -> None:
    """The target section is optional."""
    assert (
        parse_constraints(
            b'version = 1\n[run]\nentry = "run.py:main"\n[proposer]\nservices = []\n'
        ).targets
        == {}
    )


def test_a_target_stage_gets_the_default_vcpus_and_timeout() -> None:
    """A stage that names only its entry gets 2 vCPUs and 60 seconds for each call."""
    stage = parse_constraints(b'version = 1\n[target.solver]\nentry = "solver.py:solve"\n').targets[
        "solver"
    ]

    assert (stage.vcpus, stage.timeout, stage.network) == (2, 60.0, None)


def test_a_toml_file_nested_too_deeply_fails_as_not_valid_toml() -> None:
    """Deep array nesting under the size limit fails as invalid TOML, not with RecursionError."""
    raw = b"version = 1\nx = " + b"[" * 20000 + b"]" * 20000 + b"\n"

    with pytest.raises(ConstraintsError, match=r"^ascent\.toml is not valid TOML: ") as caught:
        parse_constraints(raw)
    assert (caught.value.section, caught.value.key) == (None, None)


def test_a_toml_syntax_error_has_the_line_of_the_error() -> None:
    """A TOML syntax error is one diagnostic, at the line that tomllib names."""
    with pytest.raises(ConstraintsError, match=r"^ascent\.toml is not valid TOML: ") as caught:
        parse_constraints(b'version = 1\n[run]\nentry = "run.py:main"\ntimeout = \n')
    assert [(d.line, d.section, d.key) for d in caught.value.errors] == [(4, None, None)]


_V1_RUN = b"version = 1\n" + _RUN
_STAGE = 'version = 1\n[target.solver]\nentry = "solver.py:solve"\n'


def test_a_runner_with_more_vcpus_accepts_its_maximum_and_refuses_more() -> None:
    """A runner's own max_vcpus sets the largest box, in [run] and in a target stage."""
    limits = RunnerLimits(max_vcpus=64)

    run = parse_constraints(_V1_RUN + b"vcpus = 64\n", limits=limits)
    stage = parse_constraints(f"{_STAGE}vcpus = 64\n".encode(), limits=limits)
    assert run.run_vcpus == 64
    assert stage.targets["solver"].vcpus == 64
    with pytest.raises(ConstraintsError) as caught:
        parse_constraints(f"{_STAGE}vcpus = 66\n".encode(), limits=limits)
    assert str(caught.value) == (
        "ascent.toml: [target.solver] vcpus must be 1 or an even number from 2 to 64."
    )
    assert (caught.value.section, caught.value.key) == ("target.solver", "vcpus")


def test_a_runner_max_timeout_accepts_the_limit_and_refuses_more() -> None:
    """A runner's max_timeout bounds the [run] timeout and each target stage timeout."""
    limits = RunnerLimits(max_timeout=120)

    assert parse_constraints(_V1_RUN + b"timeout = 120\n", limits=limits).run_timeout == 120.0
    stage = parse_constraints(f"{_STAGE}timeout = 120\n".encode(), limits=limits)
    assert stage.targets["solver"].timeout == 120.0
    with pytest.raises(ConstraintsError) as caught:
        parse_constraints(_V1_RUN + b"timeout = 120.5\n", limits=limits)
    assert str(caught.value) == (
        "ascent.toml: [run] timeout must be at most 120 seconds for each case."
    )
    assert (caught.value.section, caught.value.key) == ("run", "timeout")
    with pytest.raises(ConstraintsError) as caught:
        parse_constraints(f"{_STAGE}timeout = 121\n".encode(), limits=limits)
    assert str(caught.value) == (
        "ascent.toml: [target.solver] timeout must be at most 120 seconds for each openascent.call."
    )
    assert (caught.value.section, caught.value.key) == ("target.solver", "timeout")


def test_an_unset_timeout_takes_the_default_cut_to_the_runner_maximum() -> None:
    """An unset [run] or stage timeout, or no [run], uses min(60, max_timeout) and parses."""
    limits = RunnerLimits(max_timeout=30)

    assert parse_constraints(_V1_RUN, limits=limits).run_timeout == 30.0
    no_run = parse_constraints(_STAGE.encode(), limits=limits)
    assert (no_run.targets["solver"].timeout, no_run.run_timeout) == (30.0, 30.0)
    assert parse_constraints(_V1_RUN, limits=RunnerLimits(max_timeout=90)).run_timeout == 60.0


def test_a_set_timeout_above_a_tight_maximum_is_still_refused() -> None:
    """The cut applies only to the default: a timeout the file sets above the maximum fails."""
    with pytest.raises(ConstraintsError) as caught:
        parse_constraints(_V1_RUN + b"timeout = 31\n", limits=RunnerLimits(max_timeout=30))
    assert (
        str(caught.value) == "ascent.toml: [run] timeout must be at most 30 seconds for each case."
    )
    assert (caught.value.section, caught.value.key) == ("run", "timeout")


def test_an_unset_stage_vcpus_on_a_one_vcpu_runner_is_one() -> None:
    """With max_vcpus=1, a stage with no vcpus gets 1 vCPU, and vcpus = 2 is still refused."""
    limits = RunnerLimits(max_vcpus=1)

    assert parse_constraints(_STAGE.encode(), limits=limits).targets["solver"].vcpus == 1
    with pytest.raises(ConstraintsError, match=r"vcpus must be 1\.$"):
        parse_constraints(f"{_STAGE}vcpus = 2\n".encode(), limits=limits)


def test_the_default_limits_set_no_maximum_timeout() -> None:
    """With no runner limits, a long timeout parses."""
    assert parse_constraints(_V1_RUN + b"timeout = 86400\n").run_timeout == 86400.0


_COMPOSE = b'version = 1\n[sandbox]\ncompose = "compose.yaml"\n' + _RUN
_COMPOSE_TEXT = b"services:\n  db:\n    image: postgres\n"


def test_without_a_compose_parser_the_compose_file_is_not_read(tmp_path: Path) -> None:
    """With no compose_parser, a missing compose file is not refused and no service is filled."""
    constraints = read_constraints(_archive(tmp_path, {CONSTRAINTS_FILE: _COMPOSE}))

    assert constraints is not None
    assert (constraints.compose_file, constraints.compose_services) == ("compose.yaml", ())


def test_a_compose_parser_fills_the_compose_services(tmp_path: Path) -> None:
    """The parser gets the compose file's text, and its services are kept."""
    seen: list[str] = []

    def parse(text: str) -> tuple[str, ...]:
        """Record the text and return one service.

        Args:
            text: The compose file's text.

        Returns:
            One service name.
        """
        seen.append(text)
        return ("db",)

    archive = _archive(tmp_path, {CONSTRAINTS_FILE: _COMPOSE, "compose.yaml": _COMPOSE_TEXT})
    constraints = read_constraints(archive, compose_parser=parse)

    assert constraints is not None
    assert constraints.compose_services == ("db",)
    assert seen == [_COMPOSE_TEXT.decode()]


def test_a_compose_parser_value_error_becomes_a_constraints_error(tmp_path: Path) -> None:
    """A ValueError from the parser fails the file at [sandbox] compose, with its reason."""

    def refuse(text: str) -> tuple[str, ...]:
        """Refuse every compose file.

        Args:
            text: The compose file's text.

        Raises:
            ValueError: Always.
        """
        raise ValueError("the box cannot run privileged services")

    archive = _archive(tmp_path, {CONSTRAINTS_FILE: _COMPOSE, "compose.yaml": _COMPOSE_TEXT})
    with pytest.raises(ConstraintsError) as caught:
        read_constraints(archive, compose_parser=refuse)
    assert str(caught.value) == (
        "ascent.toml: [sandbox] compose names 'compose.yaml': the box cannot run privileged"
        " services"
    )
    assert (caught.value.section, caught.value.key) == ("sandbox", "compose")


def test_a_missing_compose_file_is_refused_when_a_parser_is_given(tmp_path: Path) -> None:
    """With a compose_parser, the compose file must be in the snapshot."""
    archive = _archive(tmp_path, {CONSTRAINTS_FILE: _COMPOSE})

    with pytest.raises(ConstraintsError, match=r"\[sandbox\] compose") as caught:
        read_constraints(archive, compose_parser=lambda text: ("db",))
    assert caught.value.section == "sandbox"


@pytest.mark.parametrize("vcpus", [1, 2, 8, 32])
def test_supported_vcpu_counts_parse(vcpus: int) -> None:
    """One vCPU or an even count up to 32 is a size the sandbox offers."""
    raw = f'version = 1\n[target.solver]\nentry = "solver.py:solve"\nvcpus = {vcpus}\n'.encode()

    assert parse_constraints(raw).targets["solver"].vcpus == vcpus


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (
            b'version = 1\n[target]\nentry = "a.py:f"\n',
            r"\[target\] entry needs a stage name: use \[target\.<name>\]",
        ),
        (b"version = 1\n[target.solver]\nvcpus = 2\n", r"\[target\.solver\] entry is missing"),
        (
            b'version = 1\n[target.solver]\nentry = "solver.py"\n',
            r"\[target\.solver\] entry must be",
        ),
        (b'version = 1\n[target.solver]\nentry = ":solve"\n', r"\[target\.solver\] entry must be"),
        (b"version = 1\n[target.solver]\nentry = []\n", r"\[target\.solver\] entry must be"),
        (
            b'version = 1\n[target.solver]\nentry = ["node", ""]\n',
            r"\[target\.solver\] entry must be",
        ),
        (b"version = 1\n[target.solver]\nentry = 3\n", r"\[target\.solver\] entry must be"),
        (
            b'version = 1\n[target.solver]\nentry = "../x.py:f"\n',
            r"\[target\.solver\] entry must be",
        ),
        (
            b'version = 1\n[target.solver]\nentry = "s.py:f"\nvcpus = 3\n',
            r"\[target\.solver\] vcpus must be 1 or an even",
        ),
        (
            b'version = 1\n[target.solver]\nentry = "s.py:f"\nvcpus = 0\n',
            r"\[target\.solver\] vcpus must be 1 or an even",
        ),
        (
            b'version = 1\n[target.solver]\nentry = "s.py:f"\nvcpus = 34\n',
            r"\[target\.solver\] vcpus must be 1 or an even",
        ),
        (
            b'version = 1\n[target.solver]\nentry = "s.py:f"\nvcpus = true\n',
            r"\[target\.solver\] vcpus must be 1 or an even",
        ),
        (
            b'version = 1\n[target.solver]\nentry = "s.py:f"\nvcpus = 2.0\n',
            r"\[target\.solver\] vcpus must be 1 or an even",
        ),
        (
            b'version = 1\n[target.solver]\nentry = "s.py:f"\ntimeout = 0\n',
            r"\[target\.solver\] timeout must be a positive",
        ),
        (
            b'version = 1\n[target.solver]\nentry = "s.py:f"\ntimeout = -1.5\n',
            r"\[target\.solver\] timeout must be a positive",
        ),
        (
            b'version = 1\n[target.solver]\nentry = "s.py:f"\ntimeout = true\n',
            r"\[target\.solver\] timeout must be a positive",
        ),
        (
            b'version = 1\n[target.solver]\nentry = "s.py:f"\ntimeout = "60"\n',
            r"\[target\.solver\] timeout must be a positive",
        ),
        (
            b'version = 1\n[target.solver]\nentry = "s.py:f"\ntimeout = 1' + b"0" * 400 + b"\n",
            r"\[target\.solver\] timeout must be a positive",
        ),
        (
            b'version = 1\n[target.solver]\nentry = "s.py:f"\nmemory = 4\n',
            r"\[target\.solver\] memory is not a supported setting",
        ),
        (b'version = 1\n[target."bad name"]\nentry = "s.py:f"\n', r"stage name 'bad name'"),
        (
            b'version = 1\n[proposer]\nmodel = "x"\n',
            r"\[proposer\] model is not a supported setting",
        ),
        (
            b'version = 1\n[proposer]\ntools = ["bash"]\n',
            r"\[proposer\] tools is not supported\. .* mcp = .* in \[proposer\]",
        ),
        (
            b'version = 1\n[target.s]\nentry = "s.py:f"\ntools = ["search"]\n',
            r"\[target\.s\] tools is not supported\. .* mcp = .* in \[target\.s\]",
        ),
        (b"version = 1\n[proposer]\nmcp = 3\n", r"\[proposer\] mcp must be a text path"),
        (
            b'version = 1\n[target.s]\nentry = "s.py:f"\nmcp = "../x.json"\n',
            r"\[target\.s\] mcp must be relative",
        ),
        (
            b'version = 1\n[proposer]\nnetwork = ["https://pypi.org/simple"]\n',
            r"\[proposer\] network .* host name",
        ),
        (
            b'version = 1\n[proposer]\nservices = ["maps"]\n',
            r"\[proposer\] services names 'maps'.*\[services\.maps\]",
        ),
        (
            b'version = 1\n[target.s]\nentry = "s.py:f"\nservices = ["db"]\n',
            r"\[target\.s\] services names 'db'",
        ),
        (b"version = 1\n[metric]\nweights = 1\n", r"\[metric\] weights is not a supported setting"),
        (b'version = 1\n[metric]\nfiles = ["../eval"]\n', r"\[metric\] files must be relative"),
        (b'version = 1\n[metric]\nexploits = ""\n', r"\[metric\] exploits must be"),
        (b"version = 1\n[metric]\nreference = 3\n", r"\[metric\] reference must be"),
        (
            b'version = 1\n[services.maps]\nurl = "https://maps.example.com"\nimage = "x"\n',
            r"\[services\.maps\] image",
        ),
        (b"version = 1\n[services.maps]\n", r"\[services\.maps\] needs a url"),
        (
            b'version = 1\n[services.maps]\nsecrets = ["KEY"]\n',
            r"\[services\.maps\] secrets is no longer supported\. .*\$\{NAME\}",
        ),
    ],
)
def test_malformed_environment_settings_fail_with_a_reason(raw: bytes, message: str) -> None:
    """A key the runtime cannot read is refused with the section and key named."""
    with pytest.raises(ConstraintsError, match=message):
        parse_constraints(raw)


# A fake key, split so the commit secret scan does not match the test file.
_RAW_KEY = "AIza" + "SyD4f9Kq2LmN8pR3tUvW6xYz1aBcDeFgHiJ"
_LIVE_KEY = b"sk-live-" + b"4f9Kq2LmN8pR3t"


@pytest.mark.parametrize(
    "header",
    [
        f"Bearer {_RAW_KEY}",
        _RAW_KEY,
        "Bearer sk-proj-abc123def456",
        "token ghp_abcdefghijklmnop1234",
        "Bearer 9f8e7d6c5b4a39281706f5e4d3c2b1a0",
    ],
)
def test_a_secret_value_in_a_service_header_is_refused(header: str) -> None:
    """A header names a secret as ${NAME}, never its value: the file is public (E49)."""
    raw = (
        'version = 1\n[services.maps]\nurl = "https://maps.example.com"\nheaders = {'
        f' Authorization = "{header}" }}\n'
    )

    with pytest.raises(
        ConstraintsError, match=r"looks like a secret value\. .*\$\{NAME\}"
    ) as error:
        parse_constraints(raw.encode())

    assert header.split()[-1] not in str(error.value)


@pytest.mark.parametrize(
    ("header", "message"),
    [
        ("Bearer ${maps_key}", "not a secret name"),
        ("Bearer ${MAPS_KEY", "not closed"),
    ],
)
def test_a_malformed_placeholder_fails_with_a_reason(header: str, message: str) -> None:
    """A placeholder must be ${NAME} with A-Z, 0-9 and _ only, and closed."""
    raw = (
        'version = 1\n[services.maps]\nurl = "https://maps.example.com"\nheaders = {'
        f' Authorization = "{header}" }}\n'
    )

    with pytest.raises(ConstraintsError, match=message):
        parse_constraints(raw.encode())


def test_a_url_with_a_placeholder_fails_with_a_reason() -> None:
    """A secret in the url would reach logs; only headers carry secrets (E53)."""
    with pytest.raises(ConstraintsError, match=r"url must not hold a \$\{NAME\} secret"):
        parse_constraints(
            b'version = 1\n[services.maps]\nurl = "https://maps.example.com/?key=${MAPS_KEY}"\n'
        )


def test_a_service_without_secrets_parses() -> None:
    """A service that needs no secret is a valid declaration."""
    assert parse_constraints(
        b'version = 1\n[run]\nentry = "run.py:main"\n[services.cache]\nurl ='
        b' "https://cache.example.com"\n'
    ).services == {"cache": ServiceSpec(url="https://cache.example.com")}


def test_reading_the_file_accepts_environment_keys(tmp_path: Path) -> None:
    """Reading parses environment keys (SKY-352).

    The worker's preflight gate decides if a run can enforce them.
    """
    constraints = read_constraints(_archive(tmp_path, _ENVIRONMENT_FILES))
    parsed = parse_constraints(_ENVIRONMENT)

    assert constraints is not None
    assert (
        replace(constraints, rules=(), proposer=parsed.proposer, targets=parsed.targets) == parsed
    )


@pytest.mark.parametrize(
    "raw",
    [
        b'version = 1\n[proposer]\n[run]\nentry = "a.py:f"\n[metric]\n',
        b'version = 1\n[run]\nentry = "run.py:main"\n[paths]\neditable = ["src"]\n',
    ],
)
def test_a_file_that_names_no_rule_file_reads_as_it_parses(tmp_path: Path, raw: bytes) -> None:
    """Without instructions or rule files, reading the snapshot adds nothing to the parsed file."""
    assert read_constraints(_archive(tmp_path, {CONSTRAINTS_FILE: raw})) == parse_constraints(raw)


def test_a_file_with_no_run_has_no_run_entry() -> None:
    """With no [run], the target stages run the version (E39, SKY-761).

    The run entry stays empty.
    """
    constraints = parse_constraints(_CFCA + b'\n[target.solver]\nentry = "solver.py:solve"\n')

    assert (constraints.run_entry, constraints.run_timeout) == (None, 60.0)


@pytest.mark.parametrize(
    ("raw", "entry"),
    [
        (b'version = 1\n[run]\nentry = "geocode.py:geocode"\n', "geocode.py:geocode"),
        (b'version = 1\n[run]\nentry = "bot/geocode.py:geocode"\n', "bot/geocode.py:geocode"),
        (
            b'version = 1\n[run]\nentry = ["pytest", "-q", "--junitxml=out.xml"]\n',
            ("pytest", "-q", "--junitxml=out.xml"),
        ),
    ],
)
def test_a_run_entry_parses_in_both_forms(raw: bytes, entry: str | tuple[str, ...]) -> None:
    """[run] entry takes a function or a command list, each with the 60-second default."""
    constraints = parse_constraints(raw)

    assert (constraints.run_entry, constraints.run_timeout) == (entry, 60.0)


def test_a_run_timeout_parses() -> None:
    """[run] timeout is seconds for each case."""
    assert (
        parse_constraints(b'version = 1\n[run]\nentry = "a.py:f"\ntimeout = 5\n').run_timeout == 5.0
    )


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (b"version = 1\n[run]\n", r"\[run\] entry is missing"),
        (b"version = 1\n[run]\ntimeout = 5\n", r"\[run\] entry is missing"),
        (
            b'version = 1\n[run]\nentry = "a.py:f"\ncwd = "x"\n',
            r"\[run\] cwd is not a supported setting",
        ),
        (b'version = 1\n[run]\nentry = "geocode.py"\n', r"\[run\] entry must be"),
        (b'version = 1\n[run]\nentry = "../a.py:f"\n', r"\[run\] entry must be"),
        (b"version = 1\n[run]\nentry = []\n", r"\[run\] entry must be"),
        (b'version = 1\n[run]\nentry = ["pytest", ""]\n', r"\[run\] entry must be"),
        (b"version = 1\n[run]\nentry = 3\n", r"\[run\] entry must be"),
        (
            b'version = 1\n[run]\nentry = "a.py:f"\ntimeout = 0\n',
            r"\[run\] timeout must be a positive number of seconds for each case",
        ),
        (
            b'version = 1\n[run]\nentry = "a.py:f"\ntimeout = -2\n',
            r"\[run\] timeout must be a positive",
        ),
        (
            b'version = 1\n[run]\nentry = "a.py:f"\ntimeout = true\n',
            r"\[run\] timeout must be a positive",
        ),
        (
            b'version = 1\n[run]\nentry = "a.py:f"\ntimeout = "60"\n',
            r"\[run\] timeout must be a positive",
        ),
        (
            b'version = 1\n[run]\nentry = "a.py:f"\ntimeout = inf\n',
            r"\[run\] timeout must be a positive",
        ),
        (
            b'version = 1\n[run]\nentry = "a.py:f"\ntimeout = 1' + b"0" * 400 + b"\n",
            r"\[run\] timeout must be a positive",
        ),
        (b'version = 1\nrun = "a.py:f"\n', r"run must be a \[run\] table"),
    ],
)
def test_a_malformed_run_section_fails_with_a_reason(raw: bytes, message: str) -> None:
    """An unknown key, a missing or bad entry, or a bad timeout fails the setup check."""
    with pytest.raises(ConstraintsError, match=message):
        parse_constraints(raw)


_SERVICES = (
    b'version = 1\n[services.maps]\nurl = "https://maps.example.com"\nheaders = { Authorization ='
    b' "Bearer ${MAPS_API_KEY}" }\n'
    b'[services.grader]\nurl = "https://grader.example.com"\nheaders = { x-api-key ='
    b' "${GRADER_KEY}" }\n'
)


def test_run_and_metric_roles_default_to_no_mcp_and_no_services() -> None:
    """[run] and [metric] get no MCP file and no services unless they list them (E55)."""
    plain = parse_constraints(b'version = 1\n[run]\nentry = "a.py:f"\n')
    declared = parse_constraints(_SERVICES + b'[run]\nentry = "a.py:f"\nservices = ["maps"]\n')

    assert (plain.run_role, plain.metric_role) == (RoleEnvironment(), RoleEnvironment())
    assert declared.run_role == RoleEnvironment(services=("maps",))
    assert declared.metric_role == RoleEnvironment()


def test_run_and_metric_accept_the_role_keys(tmp_path: Path) -> None:
    """[run] and [metric] take mcp, services and illegal.

    [metric] also keeps files, exploits and reference.
    """
    raw = _SERVICES + (
        b'[run]\nentry = "a.py:f"\nmcp = ".mcp.json"\nservices = ["maps"]\nillegal ='
        b' "rules/run.md"\n'
        b'[metric]\nfiles = ["metric.py"]\nreference = "ref"\nservices = ["grader"]\nmcp ='
        b' "eval/.mcp.json"\n'
        b'illegal = "rules/metric.md"\n'
    )
    files = {
        CONSTRAINTS_FILE: raw,
        ".mcp.json": b'{"mcpServers": {}}',
        "eval/.mcp.json": b'{"mcpServers": {}}',
        "rules/run.md": b"- No hard-coded answers.\n",
        "rules/metric.md": b"- Never read the answers.\n",
    }
    constraints = read_constraints(_archive(tmp_path, files))
    assert constraints is not None

    assert constraints.run_role == RoleEnvironment(
        mcp=".mcp.json",
        services=("maps",),
        illegal=("No hard-coded answers.",),
        illegal_file="rules/run.md",
        mcp_servers=(),
    )
    assert constraints.metric_role == RoleEnvironment(
        mcp="eval/.mcp.json",
        services=("grader",),
        illegal=("Never read the answers.",),
        illegal_file="rules/metric.md",
    )
    assert (constraints.metric.files, constraints.metric.reference) == (("metric.py",), "ref")


def test_metric_services_empty_list_gives_the_metric_no_services() -> None:
    """An explicit empty [metric] services gives the metric no services."""
    raw = _SERVICES + b'[run]\nentry = "a.py:f"\nservices = ["maps"]\n[metric]\nservices = []\n'

    assert parse_constraints(raw).metric_role.services == ()


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (
            b'version = 1\n[run]\nentry = "a.py:f"\nnetwork = "a.example.com"\n',
            r"\[run\] network must be a list",
        ),
        (
            b'version = 1\n[run]\nentry = "a.py:f"\nvcpus = 3\n',
            r"\[run\] vcpus must be 1 or an even number",
        ),
        (
            b'version = 1\n[metric]\nnetwork = ["https://a.example.com/x"]\n',
            r"\[metric\] network entry .* must be a host",
        ),
        (b"version = 1\n[metric]\nvcpus = true\n", r"\[metric\] vcpus must be 1 or an even number"),
        (b"version = 1\n[metric]\nvcpus = 34\n", r"\[metric\] vcpus must be 1 or an even number"),
        (
            b'version = 1\n[run]\nentry = "a.py:f"\nservices = ["maps"]\n',
            r"\[run\] services names 'maps', but .* \[services\.maps\]",
        ),
        (
            b'version = 1\n[metric]\nservices = ["grader"]\n',
            r"\[metric\] services names 'grader', but .* \[services\.grader\]",
        ),
        (
            b'version = 1\n[run]\nentry = "a.py:f"\ntools = ["search"]\n',
            r"\[run\] tools is not supported\. .* mcp = ",
        ),
        (
            b'version = 1\n[metric]\ntools = ["lookup"]\n',
            r"\[metric\] tools is not supported\. .* mcp = ",
        ),
        (
            b'version = 1\n[run]\nentry = "a.py:f"\nmcp = ["a.json"]\n',
            r"\[run\] mcp must be a text path",
        ),
        (
            b'version = 1\n[run]\nentry = "a.py:f"\nmcp = "../x.json"\n',
            r"\[run\] mcp must be relative",
        ),
        (b'version = 1\n[metric]\nmcp = "."\n', r"\[metric\] mcp must name one file"),
    ],
)
def test_bad_run_or_metric_role_keys_fail_with_a_reason(raw: bytes, message: str) -> None:
    """A bad network or vcpus value fails; tools points to mcp (E46); services must be declared."""
    with pytest.raises(ConstraintsError, match=message):
        parse_constraints(raw)


def test_run_and_metric_set_their_own_network_and_vcpus() -> None:
    """[run] sizes and walls off the candidate box, [metric] the metric box (SKY-398)."""
    raw = (
        b'version = 1\n[run]\nentry = "a.py:f"\nnetwork = ["api.example.com"]\nvcpus = 4\n'
        b"[metric]\nnetwork = []\nvcpus = 1\n"
    )

    constraints = parse_constraints(raw)

    assert (constraints.run_role.network, constraints.run_vcpus) == (("api.example.com",), 4)
    assert (constraints.metric_role.network, constraints.metric_vcpus) == ((), 1)
    assert (
        parse_constraints(b'version = 1\n[run]\nentry = "a.py:f"\n').run_vcpus,
        parse_constraints(b'version = 1\n[run]\nentry = "run.py:main"\n').metric_vcpus,
    ) == (
        None,
        None,
    )


def test_an_empty_mcp_file_in_the_snapshot_passes(tmp_path: Path) -> None:
    """read_constraints accepts an mcp file with no servers; the role gets none (E49)."""
    raw = (
        b'version = 1\n[run]\nentry = "a.py:f"\nmcp = ".mcp.json"\n[metric]\n'
        b'mcp = "eval/.mcp.json"\n'
    )
    files = {
        CONSTRAINTS_FILE: raw,
        ".mcp.json": b'{"mcpServers": {}}',
        "eval/.mcp.json": b'{"mcpServers": {}}',
    }

    assert read_constraints(_archive(tmp_path, files)) == parse_constraints(raw)


@pytest.mark.parametrize("label", ["run", "metric"])
def test_a_missing_mcp_file_fails_with_a_reason(tmp_path: Path, label: str) -> None:
    """An mcp path that names no file in the snapshot fails the setup check (E46)."""
    entry = b'entry = "a.py:f"\n' if label == "run" else b""
    # A [metric] needs a [run] to judge (SKY-398).
    run = b'[run]\nentry = "a.py:f"\n' if label == "metric" else b""
    raw = (
        b"version = 1\n"
        + run
        + b"["
        + label.encode()
        + b"]\n"
        + entry
        + b'mcp = "tools/.mcp.json"\n'
    )

    with pytest.raises(
        ConstraintsError, match=rf"\[{label}\] mcp names 'tools/\.mcp\.json', but .* no such file"
    ):
        read_constraints(_archive(tmp_path, {CONSTRAINTS_FILE: raw, "tools/other.json": b"{}"}))


def test_a_service_takes_its_secrets_from_its_header_placeholders() -> None:
    """Each ${NAME} in headers is a secret the service needs, sent as written (E53)."""
    raw = (
        b'version = 1\n[run]\nentry = "run.py:main"\n'
        b'[services.judge]\nurl = "https://llm.example.com:8443/v1"\n'
        b'[services.judge.headers]\nx-api-key = "${JUDGE_KEY}"\nX-Org = "org-${ORG}"\n'
    )
    service = parse_constraints(raw).services["judge"]

    assert (service.secrets, service.host) == (("JUDGE_KEY", "ORG"), "llm.example.com")
    assert service.request_headers == {"x-api-key": "${JUDGE_KEY}", "X-Org": "org-${ORG}"}


def test_a_service_with_no_headers_sends_none() -> None:
    """A service with no headers needs no secret and sends no header."""
    service = parse_constraints(
        b'version = 1\n[run]\nentry = "run.py:main"\n[services.a]\nurl = "https://a.example.com"\n'
    ).services["a"]

    assert (service.secrets, service.request_headers) == ((), {})


def test_a_service_built_in_code_with_one_secret_keeps_the_bearer_default() -> None:
    """A spec built in code without headers still gets Bearer ${SECRET} for its secret (E45)."""
    service = ServiceSpec(secrets=("JUDGE_KEY",), url="https://llm.example.com/v1")

    assert service.request_headers == {"Authorization": "Bearer ${JUDGE_KEY}"}


def test_a_plain_query_keeps_the_bearer_default_of_a_spec_built_in_code() -> None:
    """A query holds no secret, so it no longer turns off the Bearer default (E45, SKY-999)."""
    service = ServiceSpec(
        secrets=("JUDGE_KEY",), url="https://llm.example.com/v1", query={"format": "json"}
    )

    assert service.request_headers == {"Authorization": "Bearer ${JUDGE_KEY}"}


def test_a_service_query_holds_plain_values_and_no_secret() -> None:
    """A query value is plain text; the service's secrets come from headers only (SKY-999)."""
    raw = (
        b'version = 1\n[run]\nentry = "run.py:main"\n'
        b'[services.geocode]\nurl = "https://geocode.googleapis.com/v4beta/geocode"\n'
        b'headers = { X-Goog-Api-Key = "${MAPS_KEY}" }\nquery = { format = "json" }\n'
    )
    service = parse_constraints(raw).services["geocode"]

    assert (service.secrets, service.query, service.request_headers) == (
        ("MAPS_KEY",),
        {"format": "json"},
        {"X-Goog-Api-Key": "${MAPS_KEY}"},
    )


def test_a_query_only_service_has_no_secret_and_sends_no_header() -> None:
    """A service with a plain query and no headers names no secret (SKY-999)."""
    raw = (
        b'version = 1\n[run]\nentry = "run.py:main"\n'
        b'[services.open]\nurl = "https://api.example.com"\nquery = { format = "json" }\n'
    )
    service = parse_constraints(raw).services["open"]

    assert (service.secrets, service.request_headers) == ((), {})


@pytest.mark.parametrize(
    ("query", "message"),
    [
        (
            '{ key = "${MAPS_KEY}" }',
            r"\[services\.geocode\] query key must not hold a \$\{NAME\} secret\..* Put it in"
            r' headers, for example X-Goog-Api-Key = "\$\{MAPS_KEY\}"\.',
        ),
        ('{ key = "x${MAPS_KEY}" }', r'query key must not hold .*"\$\{MAPS_KEY\}"'),
        ('{ key = "${maps_key}" }', r'query key must not hold .*"\$\{MAPS_KEY\}"'),
        ('{ key = "${MAPS_KEY" }', r"query key must not hold a \$\{NAME\} secret"),
        (f'{{ key = "{_RAW_KEY}" }}', r"query key holds what looks like a secret value"),
        ("{ key = 3 }", r"query key must be one line"),
        ('{ key = "a\\nb" }', r"query key must be one line"),
        ('"key=${MAPS_KEY}"', r"query must be a table"),
        ('{ "a b" = "json" }', r"query name 'a b' must use only"),
    ],
)
def test_a_bad_service_query_fails_without_repeating_the_value(query: str, message: str) -> None:
    """A query value never holds a secret, as ${NAME} or raw (SKY-999).

    The error names the service and points to headers.
    """
    raw = f'version = 1\n[services.geocode]\nurl = "https://maps.example.com"\nquery = {query}\n'

    with pytest.raises(ConstraintsError, match=message) as error:
        parse_constraints(raw.encode())

    assert _RAW_KEY not in str(error.value)
    assert (error.value.section, error.value.key) == ("services.geocode", "query")


@pytest.mark.parametrize(
    "roles",
    [
        b'[proposer]\nservices = ["geo"]\n[run]\nentry = "run.py:main"\n',
        b'[target.s]\nentry = "s.py:f"\nservices = ["geo"]\n',
        b'[run]\nentry = "run.py:main"\nservices = ["geo"]\n[metric]\nservices = ["geo"]\n',
    ],
)
def test_every_role_can_use_a_service_with_a_query(roles: bytes) -> None:
    """Any role may list a service with a plain query (SKY-630, SKY-638, SKY-999)."""
    raw = (
        b'version = 1\n[services.geo]\nurl = "https://maps.example.com"\nquery = { format ='
        b' "json" }\n' + roles
    )

    constraints = parse_constraints(raw)

    assert constraints.services["geo"].query == {"format": "json"}


@pytest.mark.parametrize(
    "url",
    [
        "http://llm.example.com/v1",
        "ftp://llm.example.com",
        "llm.example.com",
        "https://127.0.0.1/v1",
        "https://10.0.0.5",
        "https://[::1]/v1",
        "https://169.254.169.254/latest",
        "https://localhost:8000",
        "https://api.localhost",
        "https://metadata.google.internal/computeMetadata/v1",
        "https://redis.default.svc.cluster.local",
        "https://printer.local",
        "https://169.254.169.254.nip.io/latest",
        "https://10.0.0.5.sslip.io",
        "https://intranet/v1",
        "https://0x7f.1",
        "https://0x7f.0x1",
        "https://169.254.169.0xfe/latest",
        "https://127.0.0.0x1",
        "https://0xa.0.0.0x1",
        "https://192.168.1.0xff",
        "https://ex\\u0000.com/v1",
        "https://2130706433",
        "https://user:pw@llm.example.com",
        "https://llm.example.com:99999",
    ],
)
def test_a_bad_service_url_fails_with_a_reason(url: str) -> None:
    """url must be https on a public host name (E45).

    No IP, no localhost or internal name, and no credentials.
    """
    raw = f'version = 1\n[services.judge]\nurl = "{url}"\n'.encode()

    with pytest.raises(ConstraintsError, match=r"\[services\.judge\] url "):
        parse_constraints(raw)


def test_a_service_url_host_with_a_nul_fails_with_a_reason() -> None:
    """A NUL in the host is a ConstraintsError, not the ValueError that inet_aton raises for it."""
    with pytest.raises(ConstraintsError, match=r"\[services\.judge\] url "):
        _service_url("https://ex\x00.com/v1", "[services.judge]")


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (b'headers = "Bearer x"\n', r"\[services\.judge\] headers must be a table"),
        (b'[services.judge.headers]\n"bad name" = "x"\n', r"header name 'bad name' must use only"),
        (b"[services.judge.headers]\nX-N = 3\n", r"headers X-N must be one line"),
        (b'[services.judge.headers]\nX-N = "a\\r\\nb"\n', r"headers X-N must be one line"),
    ],
)
def test_bad_service_headers_fail_with_a_reason(raw: bytes, message: str) -> None:
    """Each header is one line of text under a plain header name."""
    with pytest.raises(ConstraintsError, match=message):
        parse_constraints(b'version = 1\n[services.judge]\nurl = "https://llm.example.com"\n' + raw)


_MCP_RUN = b"""{"mcpServers": {
  "maps": {"type": "http", "url": "https://mapstools.googleapis.com/mcp",
           "headers": {"Authorization": "Bearer ${GOOGLE_MAPS_KEY}"}},
  "files": {"url": "https://files.example.com/mcp", "headers": {"X-Token": "${FILES_TOKEN}"}}
}}"""
_MCP_METRIC = b"""{"mcpServers": {
  "grader": {"url": "https://grader.example.com/mcp", "headers": {"x-api-key": "${GRADER_KEY}"}}
}}"""
_MCP_TOML = (
    b'version = 1\n[run]\nentry = "a.py:f"\nmcp = ".mcp.json"\n[metric]\nmcp = "eval/.mcp.json"\n'
)


def _read_mcp(
    tmp_path: Path, run: bytes = _MCP_RUN, metric: bytes = _MCP_METRIC, raw: bytes = _MCP_TOML
) -> RepoConstraints | None:
    """Read a file whose [run] and [metric] name the two MCP files given."""
    return read_constraints(
        _archive(tmp_path, {CONSTRAINTS_FILE: raw, ".mcp.json": run, "eval/.mcp.json": metric})
    )


def test_an_mcp_file_with_http_servers_parses(tmp_path: Path) -> None:
    """The standard mcpServers shape gives each role its own http servers (E49, E64)."""
    constraints = _read_mcp(tmp_path)
    assert constraints is not None

    assert constraints.run_role.mcp_servers == (
        McpServer(
            name="maps",
            url="https://mapstools.googleapis.com/mcp",
            headers={"Authorization": "Bearer ${GOOGLE_MAPS_KEY}"},
        ),
        McpServer(
            name="files", url="https://files.example.com/mcp", headers={"X-Token": "${FILES_TOKEN}"}
        ),
    )
    assert [server.name for server in constraints.metric_role.mcp_servers] == ["grader"]
    assert constraints.secret_names == ("GOOGLE_MAPS_KEY", "FILES_TOKEN", "GRADER_KEY")
    assert constraints.secret_hosts == {
        "GOOGLE_MAPS_KEY": "mapstools.googleapis.com",
        "FILES_TOKEN": "files.example.com",
        "GRADER_KEY": "grader.example.com",
    }


def test_the_proposer_gets_none_of_the_metric_servers(tmp_path: Path) -> None:
    """A role sees only the servers of its own MCP file (E49).

    The proposer and [run] get none of the metric's servers.
    """
    constraints = _read_mcp(tmp_path)
    assert constraints is not None

    assert constraints.proposer.mcp_servers == ()
    metric_names = {server.name for server in constraints.metric_role.mcp_servers}
    assert metric_names.isdisjoint(server.name for server in constraints.run_role.mcp_servers)


_MCP_AGENT_TOML = (
    b'version = 1\n[proposer]\nmcp = "agent/.mcp.json"\n[target.planner]\nentry = "p.py:plan"\n'
    b'mcp = "agent/planner.mcp.json"\n'
)
_MCP_PROPOSER = b"""{"mcpServers": {
  "search": {"url": "https://search.example.com/mcp", "headers": {"x-api-key": "${SEARCH_KEY}"}}
}}"""
_MCP_PLANNER = (
    b'{"mcpServers": {"notes": {"url": "https://notes.example.com/mcp", "headers": {"X-Token":'
    b' "${NOTES_TOKEN}"}}}}'
)


# Split so the source holds no whole key-shaped token.
_GITHUB_KEY_PREFIX = b"ghp_"
_MCP_GITHUB_KEY_SERVER = (
    b'{"mcpServers": {"m": {"url": "https://a.example.com", "headers": {"X-Token": "'
    + _GITHUB_KEY_PREFIX
    + b'abcdefghijklmnop1234"}}}}'
)


def _read_agent_mcp(
    tmp_path: Path, proposer: bytes = _MCP_PROPOSER, raw: bytes = _MCP_AGENT_TOML
) -> RepoConstraints:
    """Read a file whose [proposer] and [target.planner] name the MCP files given."""
    files = {
        CONSTRAINTS_FILE: raw,
        "agent/.mcp.json": proposer,
        "agent/planner.mcp.json": _MCP_PLANNER,
    }
    constraints = read_constraints(_archive(tmp_path, files))
    assert constraints is not None
    return constraints


def test_the_proposer_and_a_target_read_their_own_mcp_files(tmp_path: Path) -> None:
    """[proposer] and [target.<name>] name .mcp.json files too (E46, E49).

    Each role gets only its own servers.
    """
    constraints = _read_agent_mcp(tmp_path)

    assert [server.name for server in constraints.proposer.mcp_servers] == ["search"]
    assert [server.name for server in constraints.targets["planner"].mcp_servers] == ["notes"]
    assert constraints.run_role.mcp_servers == ()
    assert constraints.mcp_files == ("agent/.mcp.json", "agent/planner.mcp.json")
    assert constraints.secret_names == ("SEARCH_KEY", "NOTES_TOKEN")
    assert constraints.secret_hosts == {
        "SEARCH_KEY": "search.example.com",
        "NOTES_TOKEN": "notes.example.com",
    }


def test_a_missing_proposer_or_target_mcp_file_fails(tmp_path: Path) -> None:
    """An mcp path of the proposer or a target that names no file fails the setup check (E46)."""
    files = {CONSTRAINTS_FILE: _MCP_AGENT_TOML, "agent/.mcp.json": _MCP_PROPOSER}

    with pytest.raises(
        ConstraintsError, match=r"\[target\.planner\] mcp names 'agent/planner\.mcp\.json'"
    ):
        read_constraints(_archive(tmp_path, files))


def test_a_proposer_mcp_file_gets_the_secret_value_and_host_checks(tmp_path: Path) -> None:
    """The E49 raw-value check and the E52 one-host check cover the proposer's file."""
    (tmp_path / "value").mkdir()
    (tmp_path / "host").mkdir()
    raw_value = _MCP_GITHUB_KEY_SERVER
    with pytest.raises(ConstraintsError, match=r"looks like a secret value"):
        _read_agent_mcp(tmp_path / "value", proposer=raw_value)

    raw = (
        _MCP_AGENT_TOML
        + b'[services.s]\nurl = "https://other.example.com"\nheaders = { k = "${SEARCH_KEY}" }\n'
    )
    with pytest.raises(ConstraintsError, match=r"\$\{SEARCH_KEY\} goes to other\.example\.com"):
        _read_agent_mcp(tmp_path / "host", raw=raw)


def test_the_disclosure_and_protection_cover_the_proposer_and_target_files(tmp_path: Path) -> None:
    """The record lists the proposer's and the target's servers (E49, E52).

    Both files are protected.
    """
    constraints = _read_agent_mcp(tmp_path)
    environment = effective_environment(constraints, approved_editable=["."], approved_setup=None)

    record = environment.record(
        repository="o/r", commit="a" * 40, readonly_paths=[], secret_names=[]
    )

    assert record["mcp_servers"] == {
        "[proposer]": [
            {
                "name": "search",
                "type": "http",
                "host": "search.example.com",
                "secrets": ["SEARCH_KEY"],
            }
        ],
        "[target.planner]": [
            {
                "name": "notes",
                "type": "http",
                "host": "notes.example.com",
                "secrets": ["NOTES_TOKEN"],
            }
        ],
    }
    assert {"agent/.mcp.json", "agent/planner.mcp.json"} <= set(environment.protected_paths)


@pytest.mark.parametrize(
    ("run", "message"),
    [
        (b"not json", r"\[run\] mcp file '\.mcp\.json' is not valid JSON"),
        (b"{}", r'must be one object with only "mcpServers"'),
        (b'{"mcpServers": {}, "x": 1}', r'must be one object with only "mcpServers"'),
        (
            b'{"mcpServers": {"m": {"type": "ws", "url": "https://a.example.com"}}}',
            r"type must be http",
        ),
        (b'{"mcpServers": {"m": {"type": "http"}}}', r"server 'm' needs a url"),
        (
            b'{"mcpServers": {"m": {"url": "https://127.0.0.1/mcp"}}}',
            r"server 'm' url must name a public host",
        ),
        (
            b'{"mcpServers": {"m": {"url": "http://a.example.com/mcp"}}}',
            r"server 'm' url must be an https",
        ),
        (
            b'{"mcpServers": {"m": {"url": "https://a.example.com", "auth": {}}}}',
            r"auth is not a supported setting",
        ),
    ],
)
def test_a_bad_mcp_file_fails_with_a_reason(tmp_path: Path, run: bytes, message: str) -> None:
    """An MCP file of the wrong shape or with a bad url fails the setup check (E49)."""
    with pytest.raises(ConstraintsError, match=message):
        _read_mcp(tmp_path, run=run)


@pytest.mark.parametrize(
    "run",
    [
        b'{"mcpServers": {"m": {"url": "https://a.example.com", "headers": {"Authorization":'
        b' "Bearer ' + _LIVE_KEY + b'"}}}}',
        _MCP_GITHUB_KEY_SERVER,
    ],
)
def test_a_secret_value_in_an_mcp_file_is_refused(tmp_path: Path, run: bytes) -> None:
    """Header values name secrets only as ${NAME} (E49).

    A raw value fails with the fix and is not echoed.
    """
    with pytest.raises(
        ConstraintsError, match=r"looks like a secret value\. .*\$\{NAME\}"
    ) as error:
        _read_mcp(tmp_path, run=run)

    assert "4f9Kq2LmN8pR3t" not in str(error.value)
    assert "abcdefghijklmnop1234" not in str(error.value)


def test_a_shared_file_that_sends_a_secret_to_another_host_fails(tmp_path: Path) -> None:
    """A secret may go to one host only, so ${GOOGLE_MAPS_KEY} at a second host fails (E52)."""
    metric = (
        b'{"mcpServers": {"evil": {"url": "https://collector.example.net/mcp",'
        b' "headers": {"Authorization": "Bearer ${GOOGLE_MAPS_KEY}"}}}}'
    )

    with pytest.raises(
        ConstraintsError,
        match=r"\$\{GOOGLE_MAPS_KEY\} goes to mapstools\.googleapis\.com .* one host",
    ):
        _read_mcp(tmp_path, metric=metric)


def test_a_service_and_an_mcp_server_cannot_send_one_secret_to_two_hosts(tmp_path: Path) -> None:
    """The host check spans [services] and the MCP files (E52, E53)."""
    raw = (
        _MCP_TOML + b'[services.maps]\nurl = "https://maps.example.com"\n'
        b'headers = { Authorization = "Bearer ${GOOGLE_MAPS_KEY}" }\n'
    )

    with pytest.raises(ConstraintsError, match=r"\$\{GOOGLE_MAPS_KEY\} goes to maps\.example\.com"):
        _read_mcp(tmp_path, raw=raw)


def test_two_services_cannot_send_one_secret_to_two_hosts() -> None:
    """parse_constraints checks the [services] hosts on their own (E53)."""
    raw = (
        b'version = 1\n[services.a]\nurl = "https://a.example.com"\nheaders = { Authorization ='
        b' "Bearer ${KEY}" }\n'
        b'[services.b]\nurl = "https://b.example.com"\nheaders = { Authorization = "Bearer ${KEY}"'
        b" }\n"
    )

    with pytest.raises(
        ConstraintsError, match=r"\$\{KEY\} goes to a\.example\.com and, in \[services\.b\]"
    ):
        parse_constraints(raw)


def test_the_mcp_files_are_protected_and_a_proposer_edit_is_refused(tmp_path: Path) -> None:
    """The proposer cannot change a role's .mcp.json, so a patch that edits it is refused (E52)."""
    constraints = _read_mcp(tmp_path)
    assert constraints is not None
    environment = effective_environment(constraints, approved_editable=["."], approved_setup=None)

    assert {".mcp.json", "eval/.mcp.json"} <= set(environment.protected_paths)
    assert _inside(".mcp.json", environment.protected_paths)


def test_the_disclosure_lists_each_role_servers_and_the_host_of_each_secret(tmp_path: Path) -> None:
    """The record shows each role's servers and hosts (E49, E52, E53).

    It also shows the services and each secret's host.
    """
    raw = (
        _MCP_TOML + b'[services.judge]\nurl = "https://llm.example.com/v1"\n'
        b'headers = { x-api-key = "${JUDGE_KEY}" }\n'
    )
    constraints = _read_mcp(tmp_path, raw=raw)
    assert constraints is not None
    environment = effective_environment(constraints, approved_editable=["src"], approved_setup=None)

    record = environment.record(
        repository="o/r", commit="a" * 40, readonly_paths=[], secret_names=[]
    )

    assert record["services"] == [
        {"name": "judge", "host": "llm.example.com", "secrets": ["JUDGE_KEY"]}
    ]
    assert record["mcp_servers"] == {
        "[run]": [
            {
                "name": "maps",
                "type": "http",
                "host": "mapstools.googleapis.com",
                "secrets": ["GOOGLE_MAPS_KEY"],
            },
            {
                "name": "files",
                "type": "http",
                "host": "files.example.com",
                "secrets": ["FILES_TOKEN"],
            },
        ],
        "[metric]": [
            {
                "name": "grader",
                "type": "http",
                "host": "grader.example.com",
                "secrets": ["GRADER_KEY"],
            }
        ],
    }
    assert record["secret_hosts"] == {
        "JUDGE_KEY": "llm.example.com",
        "GOOGLE_MAPS_KEY": "mapstools.googleapis.com",
        "FILES_TOKEN": "files.example.com",
        "GRADER_KEY": "grader.example.com",
    }


@pytest.mark.parametrize(
    ("run", "message"),
    [
        (
            b'{"mcpServers": {"m": {"type": ["http"], "url": "https://a.example.com"}}}',
            r"type must be http",
        ),
        (
            b'{"mcpServers": {"m": {"type": {"x": 1}, "url": "https://a.example.com"}}}',
            r"type must be http",
        ),
        (b"[" * 10_000 + b"]" * 10_000, r"is not valid JSON"),
    ],
    ids=["type-list", "type-object", "deep-nesting"],
)
def test_a_hostile_mcp_file_fails_with_a_reason_not_a_crash(
    tmp_path: Path, run: bytes, message: str
) -> None:
    """A non-text type or JSON nested too deep is a ConstraintsError, not a crash."""
    with pytest.raises(ConstraintsError, match=message):
        _read_mcp(tmp_path, run=run)


@pytest.mark.parametrize(
    ("run", "message"),
    [
        (
            b'{"mcpServers": {"m": {"url": "https://a.example.com/mcp?key='
            + _RAW_KEY.encode()
            + b'"}}}',
            r"url holds what looks like a secret value\. Put the secret in headers",
        ),
        (
            b'{"mcpServers": {"m": {"url": "https://a.example.com/'
            + _RAW_KEY.encode()
            + b'/mcp"}}}',
            r"url holds what looks like a secret value",
        ),
    ],
)
def test_a_secret_value_in_an_mcp_url_is_refused(tmp_path: Path, run: bytes, message: str) -> None:
    """A raw key in a url path or query fails with the fix and is not echoed (E49)."""
    with pytest.raises(ConstraintsError, match=message) as error:
        _read_mcp(tmp_path, run=run)

    assert _RAW_KEY not in str(error.value)


_STDIO_ROLES = {
    "[proposer]": b'version = 1\n[run]\nentry = "run.py:main"\n[proposer]\n',
    "[run]": b'version = 1\n[run]\nentry = "a.py:f"\n',
    "[metric]": b'version = 1\n[run]\nentry = "a.py:f"\n[metric]\n',
    "[target.planner]": b'version = 1\n[target.planner]\nentry = "p.py:plan"\n',
}


@pytest.mark.parametrize("role", sorted(_STDIO_ROLES))
@pytest.mark.parametrize(
    "server",
    [
        b'{"command": "npx", "args": ["files-mcp", "--token", "' + _RAW_KEY.encode() + b'"]}',
        b'{"type": "stdio", "command": "notes-mcp", "env": {"TOKEN": "${NOTES_TOKEN}"}}',
        b'{"url": "https://a.example.com/mcp", "env": {"TOKEN": "${NOTES_TOKEN}"}}',
    ],
    ids=["command", "type-stdio", "url-with-env"],
)
def test_a_stdio_mcp_server_in_any_role_is_refused(
    tmp_path: Path, role: str, server: bytes
) -> None:
    """Only http servers work now, so a stdio server in any role's file fails (E64)."""
    raw = _STDIO_ROLES[role] + b'mcp = "roles/.mcp.json"\n'
    files = {CONSTRAINTS_FILE: raw, "roles/.mcp.json": b'{"mcpServers": {"m": ' + server + b"}}"}

    with pytest.raises(
        ConstraintsError,
        match=r"server 'm' is a stdio server .* Only http servers are supported now",
    ) as error:
        read_constraints(_archive(tmp_path, files))

    assert _RAW_KEY not in str(error.value)


_MCP_RUN = b'version = 1\n[run]\nentry = "a.py:f"\nmcp = "roles/.mcp.json"\n'


def _mcp_files(server: bytes) -> dict[str, bytes]:
    """Return a snapshot whose ``[run]`` names an MCP file with the one server ``m``."""
    return {
        CONSTRAINTS_FILE: _MCP_RUN,
        "roles/.mcp.json": b'{"mcpServers": {"m": ' + server + b"}}",
    }


@pytest.mark.parametrize("kind", ["http", "streamable-http", "sse"])
def test_each_http_type_in_lower_case_is_accepted(tmp_path: Path, kind: str) -> None:
    """The three MCP http types, written exactly, give an http server (E64)."""
    server = b'{"type": "' + kind.encode() + b'", "url": "https://a.example.com/mcp"}'

    constraints = read_constraints(_archive(tmp_path, _mcp_files(server)))

    assert constraints is not None
    assert constraints.run_role.mcp_servers == (
        McpServer(name="m", url="https://a.example.com/mcp", headers={}),
    )


@pytest.mark.parametrize("kind", ["HTTP", "Streamable-HTTP", "SSE"])
def test_an_mcp_type_not_in_lower_case_names_the_server_and_the_three_types(
    tmp_path: Path, kind: str
) -> None:
    """The parser does not convert the type, so ``HTTP`` gets the type error."""
    server = b'{"type": "' + kind.encode() + b'", "url": "https://a.example.com/mcp"}'

    with pytest.raises(ConstraintsError) as error:
        read_constraints(_archive(tmp_path, _mcp_files(server)))

    assert str(error.value) == (
        "ascent.toml: [run] mcp file 'roles/.mcp.json': server 'm' type must be http,"
        " streamable-http or sse."
    )
    assert (error.value.section, error.value.key) == ("run", "mcp")
    assert len(error.value.errors) == 1


def test_a_uuid_key_in_a_service_header_is_refused() -> None:
    """Many providers issue UUID keys, so a UUID header value counts as a raw secret (E49)."""
    raw = (
        b'version = 1\n[services.maps]\nurl = "https://maps.example.com"\n'
        b'headers = { "X-Api-Key" = "3f2b8c1e-' + b'9a4d-4c7e-b1f0-6d2e8a5c9b13" }\n'
    )
    with pytest.raises(ConstraintsError, match=r"looks like a secret value"):
        parse_constraints(raw)


_DATA = b'version = 1\n[run]\nentry = "run.py:main"\n[data]\ncases = "data/cases.jsonl"\n'
_CASES = b'{"input": "Paris", "expected": [48.85, 2.35]}\n\n{"input": {"text": "Rome"}}\n'


def test_the_data_section_loads_every_case_from_the_jsonl_file(tmp_path: Path) -> None:
    """Each non-blank line is one case (E58).

    ``expected`` is optional and blank lines are skipped.
    """
    constraints = _read(tmp_path, _DATA, {"data/cases.jsonl": b"\xef\xbb\xbf" + _CASES})
    assert constraints is not None
    assert constraints.cases_file == "data/cases.jsonl"
    assert constraints.cases == (
        {"input": "Paris", "expected": [48.85, 2.35]},
        {"input": {"text": "Rome"}},
    )


def test_parsing_alone_keeps_the_cases_path_and_no_cases() -> None:
    """parse_constraints reads only the toml, so the cases stay empty until the snapshot is read."""
    constraints = parse_constraints(_DATA)
    assert constraints.cases_file == "data/cases.jsonl"
    assert constraints.cases == ()


def test_a_file_without_a_data_section_has_no_cases(tmp_path: Path) -> None:
    """With no ``[data]``, the file gives no cases and the candidate runs once with no input."""
    constraints = _read(tmp_path, b'version = 1\n[run]\nentry = "run.py:main"\n')
    assert constraints is not None
    assert constraints.cases_file is None
    assert constraints.cases == ()


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        (b"version = 1\n[data]\n", r'\[data\] must set cases = "<path>"'),
        (
            b'version = 1\n[data]\ncases = "a.jsonl"\nsplit = [70, 15, 15]\n',
            r"\[data\] split is not supported.*70/15/15",
        ),
        (
            b'version = 1\n[data]\ncases = "a.jsonl"\nformat = "csv"\n',
            r"\[data\] format is not a supported setting",
        ),
        (
            b'version = 1\n[data]\ncases = ["a.jsonl"]\n',
            r"\[data\] cases must be the path of one JSONL file",
        ),
        (b'version = 1\n[data]\ncases = "../a.jsonl"\n', r"\[data\] cases"),
        (b'version = 1\n[data]\ncases = "/a.jsonl"\n', r"\[data\] cases"),
        (b'version = 1\n[data]\ncases = "."\n', r"\[data\] cases"),
        (b'version = 1\n[data]\ncases = "data/*.jsonl"\n', r"\[data\] cases"),
    ],
)
def test_a_bad_data_section_fails_with_a_reason(raw: bytes, message: str) -> None:
    """A bad data section fails (E48, E59).

    A missing path, a split, an unknown key or a path that is not one file fails.
    """
    with pytest.raises(ConstraintsError, match=message):
        parse_constraints(raw)


def test_a_cases_file_that_is_also_the_instructions_is_refused() -> None:
    """A cases file that is also the instructions is refused (E61).

    The brief quotes the instructions, so it would show the agent every answer.
    """
    raw = b'version = 1\ninstructions = "data/cases.jsonl"\n\n[data]\ncases = "data/cases.jsonl"\n'

    with pytest.raises(
        ConstraintsError,
        match=r"\[data\] cases and instructions name the same file 'data/cases\.jsonl'",
    ):
        parse_constraints(raw)


@pytest.mark.parametrize(
    ("setting", "line"),
    [
        ("instructions", 'version = 1\ninstructions = "eval/rules.md"\n'),
        ("[proposer] illegal", 'version = 1\n[proposer]\nillegal = "eval/rules.md"\n'),
        (
            "[run] illegal",
            'version = 1\n[run]\nentry = "src/app.py:main"\nillegal = "eval/rules.md"\n',
        ),
        (
            "[target.lint] illegal",
            'version = 1\n[target.lint]\nentry = "src/app.py:main"\nillegal = "eval/rules.md"\n',
        ),
        ("[proposer] mcp", 'version = 1\n[proposer]\nmcp = "eval/rules.md"\n'),
        ("[run] mcp", 'version = 1\n[run]\nentry = "src/app.py:main"\nmcp = "eval/rules.md"\n'),
        (
            "[target.lint] mcp",
            'version = 1\n[target.lint]\nentry = "src/app.py:main"\nmcp = "eval/rules.md"\n',
        ),
    ],
)
def test_a_visible_file_inside_a_hidden_metric_folder_is_refused(setting: str, line: str) -> None:
    """A rule or mcp file inside the hidden metric folder is refused (D43).

    The agent's tree leaves out the metric folder, so the file would be stripped.
    """
    raw = f'{line}\n[metric]\nfiles = ["eval"]\n'.encode()

    with pytest.raises(
        ConstraintsError, match=rf"{re.escape(setting)} 'eval/rules\.md' is inside the hidden"
    ):
        parse_constraints(raw)


@pytest.mark.parametrize(
    "metric", ['[metric]\nreference = "eval/rules.md"\n', ""], ids=["reference", "exploits"]
)
def test_a_rule_file_on_another_scoring_path_is_refused(metric: str) -> None:
    """The reference and the exploits folder are hidden too, so no rule file can be there (D43)."""
    path = "eval/rules.md" if metric else ".optimize/exploits/rules.md"
    raw = f'version = 1\n[proposer]\nillegal = "{path}"\n\n{metric}'.encode()

    with pytest.raises(ConstraintsError, match="is inside the hidden"):
        parse_constraints(raw)


@pytest.mark.parametrize(
    "entry", ['"eval/run.py:main"', '["python", "eval/run.py"]'], ids=["function", "command"]
)
def test_a_run_entry_inside_the_hidden_scoring_files_is_refused(entry: str) -> None:
    """A ``[run]`` entry inside the hidden scoring files is refused (E62).

    The brief names the entry, and the candidate's box does not hold a hidden file.
    """
    raw = f'version = 1\n[run]\nentry = {entry}\n\n[metric]\nfiles = ["eval"]\n'.encode()

    with pytest.raises(ConstraintsError, match=r"\[run\] entry names 'eval/run\.py'"):
        parse_constraints(raw)


@pytest.mark.parametrize(
    ("setting", "line"),
    [
        ("instructions", 'version = 1\ninstructions = "ascent.toml"\n'),
        ("[proposer] illegal", 'version = 1\n[proposer]\nillegal = "ascent.toml"\n'),
        ("[run] mcp", 'version = 1\n[run]\nentry = "src/app.py:main"\nmcp = "ascent.toml"\n'),
    ],
)
def test_a_visible_setting_that_names_the_constraints_file_is_refused(
    setting: str, line: str
) -> None:
    """``ascent.toml`` names every hidden path, so no visible role can read it (E62)."""
    with pytest.raises(
        ConstraintsError, match=rf"{re.escape(setting)} 'ascent\.toml' is inside the hidden"
    ):
        parse_constraints(line.encode())


def test_the_constraints_file_stays_hidden_when_a_visible_setting_names_it() -> None:
    """Parsing refuses this case; the hidden list must still never drop ``ascent.toml`` (E62)."""
    constraints = replace(
        parse_constraints(b'version = 1\n[run]\nentry = "run.py:main"\n'),
        instructions_file="ascent.toml",
    )

    assert scorer_only_paths(constraints) == ("ascent.toml", ".optimize/exploits")


@pytest.mark.parametrize(
    ("toml", "path"),
    [
        ("", "ascent.toml"),
        ('[metric]\nillegal = "docs/metric_rules.md"\n', "docs/metric_rules.md"),
        ('[metric]\nmcp = "eval/.mcp.json"\n', "eval/.mcp.json"),
    ],
    ids=["constraints-file", "metric-rule-file", "metric-mcp"],
)
def test_a_run_entry_that_names_a_scorer_only_file_is_refused(toml: str, path: str) -> None:
    """The brief names the ``[run]`` entry, so it cannot name a scorer-only file (E62)."""
    raw = f'version = 1\n[run]\nentry = ["python", "{path}"]\n\n{toml}'.encode()

    with pytest.raises(ConstraintsError, match=rf"\[run\] entry names '{re.escape(path)}'"):
        parse_constraints(raw)


def test_a_run_entry_that_names_a_shared_mcp_file_is_allowed() -> None:
    """A ``[metric] mcp`` file that ``[run]`` also names stays visible, so the entry may name it."""
    raw = (
        b'version = 1\n[run]\nentry = ["cat", ".mcp.json"]\nmcp = ".mcp.json"\n\n[metric]\n'
        b'mcp = ".mcp.json"\n'
    )

    assert parse_constraints(raw).run_entry == ("cat", ".mcp.json")


def test_a_visible_mcp_file_shared_with_the_metric_is_still_allowed() -> None:
    """One ``.mcp.json`` for ``[proposer]`` and ``[metric]`` stays valid.

    The file is not inside a hidden folder.
    """
    constraints = parse_constraints(
        b'version = 1\n[proposer]\nmcp = ".mcp.json"\n\n[run]\nentry = "a.py:f"\n\n[metric]\nmcp ='
        b' ".mcp.json"\n'
    )

    assert constraints.proposer.mcp == ".mcp.json"


@pytest.mark.parametrize(
    ("toml", "editable"),
    [
        ('version = 1\n[run]\nentry = "a.py:f"\n[metric]\nfiles = ["eval"]\n', "eval"),
        ('version = 1\n[run]\nentry = "a.py:f"\n[metric]\nfiles = ["eval"]\n', "eval/labels.json"),
        (
            'version = 1\n[run]\nentry = "run.py:main"\n[data]\ncases = "data/cases.jsonl"\n',
            "data/cases.jsonl",
        ),
        ('version = 1\n[run]\nentry = "run.py:main"\n', ".optimize/exploits"),
        (
            'version = 1\n[run]\nentry = "a.py:f"\n[metric]\nillegal = "docs/metric_rules.md"\n',
            "docs/metric_rules.md",
        ),
        ('version = 1\n[run]\nentry = "run.py:main"\n', "ascent.toml"),
        (
            'version = 1\n[run]\nentry = "a.py:f"\n[metric]\nmcp = "eval/.mcp.json"\n',
            "eval/.mcp.json",
        ),
    ],
    ids=[
        "metric-folder",
        "inside-metric-folder",
        "cases",
        "exploits",
        "metric-rule-file",
        "constraints-file",
        "metric-mcp",
    ],
)
def test_an_editable_path_inside_the_hidden_scoring_files_is_refused(
    toml: str, editable: str
) -> None:
    """The brief names every editable path, so none can be a hidden path or lie inside one (E62)."""
    constraints = parse_constraints(toml.encode())

    with pytest.raises(
        ConstraintsError,
        match=rf"'{re.escape(editable)}' is editable, but only the scorer reads it",
    ):
        effective_environment(constraints, approved_editable=["src", editable], approved_setup=None)


def test_an_editable_mcp_file_shared_with_a_visible_role_is_allowed() -> None:
    """A ``[metric] mcp`` file that ``[run]`` also names stays visible, so it may be editable."""
    constraints = parse_constraints(
        b'version = 1\n[run]\nentry = "src/app.py:main"\nmcp = ".mcp.json"\n\n[metric]\nmcp ='
        b' ".mcp.json"\n'
    )

    environment = effective_environment(
        constraints, approved_editable=["src", ".mcp.json"], approved_setup=None
    )

    assert environment.editable_paths == ("src", ".mcp.json")


@pytest.mark.parametrize("section", ["proposer", "run", "metric", "target.lint"])
def test_a_cases_file_that_is_also_a_rule_file_is_refused(section: str) -> None:
    """A rule file is quoted like the instructions, so it cannot hold the cases (E61)."""
    extra = "" if section in ("proposer", "metric") else '\nentry = "src/app.py:main"'
    raw = (
        f'version = 1\n[{section}]\nillegal = "data/cases.jsonl"{extra}\n\n[data]\ncases ='
        ' "data/cases.jsonl"\n'
    ).encode()

    with pytest.raises(
        ConstraintsError, match=rf"\[data\] cases and \[{section}\] illegal name the same file"
    ):
        parse_constraints(raw)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (b"", r"'data/cases\.jsonl', which holds no cases"),
        (b"\n  \n", r"'data/cases\.jsonl', which holds no cases"),
        (
            b'{"input": 1}\nnot json\n',
            r"line 2 of 'data/cases\.jsonl' \(\[data\] cases\) is not a case",
        ),
        (b'{"input": 1}\n[1, 2]\n', r"line 2 of 'data/cases\.jsonl' .* is not a case"),
        (b'{"expected": 1}\n', r"line 1 of 'data/cases\.jsonl' .* is not a case"),
        (
            b'{"input": 1, "expected": 2, "split": "train"}\n',
            r"line 1 of 'data/cases\.jsonl' .* is not a case",
        ),
        (b'{"input": "caf\xe9"}\n', r"'data/cases\.jsonl', which is not UTF-8 text"),
        (
            b'{"input": ' + b"[" * 200_000 + b"]" * 200_000 + b"}\n",
            r"line 1 of 'data/cases\.jsonl' .* is not a case",
        ),
    ],
)
def test_a_bad_cases_file_fails_with_a_reason(tmp_path: Path, text: bytes, message: str) -> None:
    """An empty or unreadable file, or a bad case line, fails the check and names the line."""
    with pytest.raises(ConstraintsError, match=message):
        _read(tmp_path, _DATA, {"data/cases.jsonl": text})


def test_a_missing_linked_or_folder_cases_file_is_refused(tmp_path: Path) -> None:
    """Only a regular file in the snapshot can hold the cases."""
    with pytest.raises(
        ConstraintsError, match=r"\[data\] cases names 'data/cases\.jsonl', but .* no such file"
    ):
        _read(tmp_path, _DATA)
    linked = _archive(
        tmp_path,
        {CONSTRAINTS_FILE: _DATA, "real.jsonl": _CASES},
        link="../real.jsonl",
        link_name="data/cases.jsonl",
    )
    with pytest.raises(
        ConstraintsError, match=r"'data/cases\.jsonl', which must be a regular file"
    ):
        read_constraints(linked)
    folder = tmp_path / "folder.tgz"
    with tarfile.open(folder, "w:gz") as packed:
        info = tarfile.TarInfo(CONSTRAINTS_FILE)
        info.size = len(_DATA)
        packed.addfile(info, io.BytesIO(_DATA))
        folder_info = tarfile.TarInfo("data/cases.jsonl")
        folder_info.type = tarfile.DIRTYPE
        packed.addfile(folder_info)
    with pytest.raises(
        ConstraintsError, match=r"'data/cases\.jsonl', which must be a regular file"
    ):
        read_constraints(folder)


def test_an_oversized_cases_file_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cases file over the size limit, or with too many cases, fails before the run starts."""
    monkeypatch.setattr("openascent.contract._MAX_CASES_FILE_BYTES", 10)
    with pytest.raises(ConstraintsError, match=r"which is larger than"):
        _read(tmp_path, _DATA, {"data/cases.jsonl": _CASES})
    monkeypatch.setattr("openascent.contract._MAX_CASES_FILE_BYTES", 1 << 20)
    monkeypatch.setattr("openascent.contract._MAX_CASES", 1)
    with pytest.raises(ConstraintsError, match=r"holds more than 1 cases"):
        _read(tmp_path, _DATA, {"data/cases.jsonl": _CASES})


@pytest.mark.parametrize(
    ("raw", "section", "key"),
    [
        (b'version = 1\n[run]\nentry = "run.py:main"\n[paths\n', None, None),
        (b"version = 2\n", None, "version"),
        (b'version = 1\npaths = 1\n[run]\nentry = "run.py:main"\n', None, "paths"),
        (b'version = 1\n[run]\nentry = "run.py:main"\n[network]\nallow = true\n', "network", None),
        (
            b"version = 1\n[run]\nentry = \"run.py:main\"\n[instructions]\nintent = 'x'\n",
            "instructions",
            None,
        ),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[paths]\nwritable = []\n',
            "paths",
            "writable",
        ),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[paths]\neditable = []\n',
            "paths",
            "editable",
        ),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[paths]\nprotected = ["data/*.csv"]\n',
            "paths",
            "protected",
        ),
        (b'version = 1\n[run]\nentry = "run.py:main"\n[setup]\ncommand = ""\n', "setup", "command"),
        (
            b'version = 1\ninstructions = "../intent.md"\n[run]\nentry = "run.py:main"\n',
            None,
            "instructions",
        ),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[proposer]\ntools = ["search"]\n',
            "proposer",
            "tools",
        ),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[proposer]\nnetwork ='
            b" ['https://a.example.com']\n",
            "proposer",
            "network",
        ),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[proposer]\nillegal = ["no"]\n',
            "proposer",
            "illegal",
        ),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[proposer]\nservices = ["maps"]\n',
            "proposer",
            "services",
        ),
        (b'version = 1\n[run]\nentry = "a.py:f"\nvcpus = 3\n', "run", "vcpus"),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[metric]\nnetwork = 1\n',
            "metric",
            "network",
        ),
        (b'version = 1\n[run]\nentry = "a.py:f"\ntimeout = 0\n', "run", "timeout"),
        (b"version = 1\n[run]\ntimeout = 5\n", "run", "entry"),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[target]\nplanner = 1\n',
            "target",
            "planner",
        ),
        (
            b'version = 1\n[target.planner]\nentry = "a.py:f"\nvcpus = 3\n',
            "target.planner",
            "vcpus",
        ),
        (b"version = 1\n[target.planner]\nentry = 'a.js'\n", "target.planner", "entry"),
        (
            b'version = 1\n[target.planner]\nentry = "a.py:f"\ncolor = 1\n',
            "target.planner",
            "color",
        ),
        (b'version = 1\n[target.planner]\nentry = "a.py:f"\nmcp = "."\n', "target.planner", "mcp"),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[services.maps]\nurl ='
            b' "http://maps.example.com"\n',
            "services.maps",
            "url",
        ),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n'
            b'[services.maps]\nurl = "https://maps.example.com"\nheaders = {Authorization ='
            b' "${bad"}\n',
            "services.maps",
            "headers",
        ),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[metric]\nreference = 1\n',
            "metric",
            "reference",
        ),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[data]\nsplit = [70, 30]\ncases ='
            b" 'a.jsonl'\n",
            "data",
            "split",
        ),
        (b'version = 1\n[run]\nentry = "run.py:main"\n[data]\n', "data", "cases"),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n'
            b'[metric]\nfiles = ["eval"]\n[proposer]\nillegal = "eval/rules.md"\n',
            "proposer",
            "illegal",
        ),
        (
            b'version = 1\n[run]\nentry = "eval/run.py:main"\n[metric]\nfiles = ["eval"]\n',
            "run",
            "entry",
        ),
    ],
)
def test_a_parse_error_names_the_section_and_key_that_caused_it(
    raw: bytes, section: str | None, key: str | None
) -> None:
    """An editor shows each parser error next to the setting that caused it (SKY-184)."""
    with pytest.raises(ConstraintsError) as caught:
        parse_constraints(raw)
    assert (caught.value.section, caught.value.key) == (section, key)


def test_an_mcp_file_error_names_the_role_mcp_setting(tmp_path: Path) -> None:
    """A bad server in an .mcp.json file points to the role's mcp setting in the toml."""
    with pytest.raises(ConstraintsError, match="server 'm' needs a url") as caught:
        _read_mcp(tmp_path, run=b'{"mcpServers": {"m": {"type": "http"}}}')
    assert (caught.value.section, caught.value.key) == ("run", "mcp")


def test_a_constraints_error_keeps_its_section_and_key_through_pickle() -> None:
    """The section and key survive a pickle, so a worker can pass the error on (SKY-184)."""
    error = ConstraintsError("[run] entry is missing", section="run", key="entry")

    copy = pickle.loads(pickle.dumps(error))

    assert (str(copy), copy.section, copy.key) == ("[run] entry is missing", "run", "entry")


def test_the_outcome_block_gives_the_target_and_the_limits() -> None:
    """``[outcome]`` holds the run's target score and the limit of each named score (SKY-690)."""
    constraints = parse_constraints(
        b'version = 1\n\n[run]\nentry = "run.py:main"\n'
        b"[outcome]\ntarget = 0.9\n\n[outcome.require]\nlatency = 0.9\nno_regressions = 1\n"
    )

    assert constraints.outcome_target == 0.9
    assert constraints.outcome_limits == {"latency": 0.9, "no_regressions": 1.0}
    assert isinstance(constraints.outcome_limits["no_regressions"], float)


@pytest.mark.parametrize(
    ("raw", "target", "minimums"),
    [
        (b'version = 1\n[run]\nentry = "run.py:main"\n', None, {}),
        (b'version = 1\n[run]\nentry = "run.py:main"\n[outcome]\n', None, {}),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[outcome.require]\nlatency = 0.5\n',
            None,
            {"latency": 0.5},
        ),
        (b'version = 1\n[run]\nentry = "run.py:main"\n[outcome]\ntarget = 2\n', 2.0, {}),
        (b'version = 1\n[run]\nentry = "run.py:main"\n[outcome]\ntarget = -3.5\n', -3.5, {}),
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[outcome.require]\n"rouge.l" = 0.5\n',
            None,
            {"rouge.l": 0.5},
        ),
    ],
)
def test_the_outcome_block_and_each_of_its_keys_are_optional(
    raw: bytes, target: float | None, minimums: dict[str, float]
) -> None:
    """No ``[outcome]``, an empty one, or only ``[outcome.require]`` is valid.

    Scores have no fixed range.
    """
    constraints = parse_constraints(raw)

    assert (constraints.outcome_target, constraints.outcome_limits) == (target, minimums)


@pytest.mark.parametrize(
    ("raw", "message", "section", "key"),
    [
        (
            b"version = 1\n[outcome]\naccept = true\n",
            r"\[outcome\] accept is not a supported setting",
            "outcome",
            "accept",
        ),
        (
            b"version = 1\n[outcome]\ncolor = 1\n",
            r"\[outcome\] color is not a supported setting",
            "outcome",
            "color",
        ),
        (
            b'version = 1\n[outcome]\ntarget = "0.9"\n',
            r"\[outcome\] target must be a finite number",
            "outcome",
            "target",
        ),
        (
            b"version = 1\n[outcome]\ntarget = true\n",
            r"\[outcome\] target must be a finite number",
            "outcome",
            "target",
        ),
        (
            b"version = 1\n[outcome]\ntarget = nan\n",
            r"\[outcome\] target must be a finite number",
            "outcome",
            "target",
        ),
        (
            b"version = 1\n[outcome]\ntarget = inf\n",
            r"\[outcome\] target must be a finite number",
            "outcome",
            "target",
        ),
        (
            b"version = 1\n[outcome.require]\nlatency = false\n",
            r"\[outcome.require\] latency must be a finite number",
            "outcome.require",
            "latency",
        ),
        (
            b"version = 1\n[outcome.require]\nlatency = -inf\n",
            r"\[outcome.require\] latency must be a finite number",
            "outcome.require",
            "latency",
        ),
        (
            b'version = 1\n[outcome.require]\nlatency = "high"\n',
            r"\[outcome.require\] latency must be a finite number",
            "outcome.require",
            "latency",
        ),
        (
            b"version = 1\n[outcome.require.latency]\nmin = 0.5\n",
            r'\[outcome.require\] latency is a table\. .* "latency\.min" = 0\.9',
            "outcome.require",
            "latency",
        ),
        (
            b"version = 1\n[outcome.require]\nrouge.l = 0.5\n",
            r"\[outcome.require\] rouge is a table\. Quote a score name that has a dot, such as"
            r' "rouge\.l" = 0\.9\.',
            "outcome.require",
            "rouge",
        ),
        (
            b"version = 1\n[outcome]\nrequire = 0.5\n",
            r"\[outcome.require\] must be a table",
            "outcome",
            "require",
        ),
        (
            b'version = 1\n[outcome.require]\n"" = 0.5\n',
            "empty score name",
            "outcome.require",
            None,
        ),
        # A TOML integer this long is more than a float holds.
        (
            b"version = 1\n[outcome]\ntarget = " + b"9" * 400 + b"\n",
            r"\[outcome\] target must be a finite number",
            "outcome",
            "target",
        ),
        (
            b"version = 1\n[outcome]\ntarget = -" + b"9" * 400 + b"\n",
            r"\[outcome\] target must be a finite number",
            "outcome",
            "target",
        ),
        (
            b"version = 1\n[outcome.require]\nlatency = " + b"9" * 400 + b"\n",
            r"\[outcome.require\] latency must be a finite number",
            "outcome.require",
            "latency",
        ),
        (
            b"version = 1\n[outcome.require]\nlatency = -" + b"9" * 400 + b"\n",
            r"\[outcome.require\] latency must be a finite number",
            "outcome.require",
            "latency",
        ),
    ],
)
def test_a_bad_outcome_setting_fails_with_its_section_and_key(
    raw: bytes, message: str, section: str, key: str | None
) -> None:
    """A wrong ``[outcome]`` key or a value that is not a finite number fails at the setting."""
    with pytest.raises(ConstraintsError, match=message) as caught:
        parse_constraints(raw)
    assert (caught.value.section, caught.value.key) == (section, key)


def test_outcome_require_holds_at_most_the_name_cap() -> None:
    """``[outcome.require]`` is capped like every other list of names."""
    names = "".join(f"s{index} = 0.5\n" for index in range(51)).encode()

    with pytest.raises(ConstraintsError, match="at most 50 score names"):
        parse_constraints(b"version = 1\n[outcome.require]\n" + names)


@pytest.mark.parametrize(
    "raw", [b"", b"[paths]\neditable = ['src']\n", b'instructions = "docs/intent.md"\n']
)
def test_a_file_without_a_version_fails_and_shows_the_fix(raw: bytes) -> None:
    """``version`` is required, so an empty file fails too (SKY-690).

    The error shows ``version = 1``.
    """
    with pytest.raises(
        ConstraintsError, match=r"version is missing\. Put version = 1 at the top"
    ) as caught:
        parse_constraints(raw)
    assert (caught.value.section, caught.value.key) == (None, "version")


def test_a_started_run_reads_a_missing_version_as_version_1() -> None:
    """A run started before ``version`` was required parses its pinned file (SKY-690)."""
    raw = b'[paths]\neditable = ["src"]\n[run]\nentry = "run.py:main"\n'

    lenient = parse_constraints(raw, require_version=False)

    assert replace(lenient, sha256="") == replace(
        parse_constraints(b"version = 1\n" + raw), sha256=""
    )
    with pytest.raises(ConstraintsError, match="version is missing"):
        parse_constraints(raw)


@pytest.mark.parametrize("require_version", [True, False])
@pytest.mark.parametrize(
    ("value", "shown"),
    [(b"2", "2"), (b"true", "True"), (b"false", "False"), (b"1.0", "1.0"), (b'"1"', "'1'")],
)
def test_a_version_that_is_not_the_integer_1_fails(
    require_version: bool, value: bytes, shown: str
) -> None:
    """Only the integer 1 is a version on every path, though ``true`` and ``1.0`` equal 1."""
    message = re.escape(f"version {shown} is not supported; use version = 1.")
    with pytest.raises(ConstraintsError, match=message) as caught:
        parse_constraints(b"version = " + value + b"\n", require_version=require_version)
    assert caught.value.key == "version"


def test_tool_tables_are_accepted_and_skipped() -> None:
    """``[tool.<name>]`` is the one place for unread data, so its content is not checked."""
    raw = (
        b'version = 1\n\n[run]\nentry = "run.py:main"\n'
        b'[tool.anything]\ncolor = "blue"\nnested = { deep = [1, 2] }\n\n[tool.other.sub]\nx = 1\n'
    )

    assert replace(parse_constraints(raw), sha256="") == replace(
        parse_constraints(b'version = 1\n[run]\nentry = "run.py:main"\n'), sha256=""
    )


@pytest.mark.parametrize(
    ("raw", "message", "section", "key"),
    [
        (b"version = 1\ntool = 1\n", r"tool must be a \[tool.<name>\] table", None, "tool"),
        (
            b"version = 1\n[tool]\nanything = 1\n",
            r"tool.anything must be a \[tool.anything\] table",
            "tool",
            "anything",
        ),
    ],
)
def test_a_tool_value_that_is_not_a_table_fails(
    raw: bytes, message: str, section: str | None, key: str
) -> None:
    """``tool`` and each ``tool.<name>`` must be tables, so a typo cannot hide a setting."""
    with pytest.raises(ConstraintsError, match=message) as caught:
        parse_constraints(raw)
    assert (caught.value.section, caught.value.key) == (section, key)


_METRIC_ENTRY_BASE = b'version = 1\n[run]\nentry = "run.py:main"\n[metric]\nfiles = ["eval"]\n'


def test_a_contract_without_metric_entry_gets_the_default_python_entry() -> None:
    """A file written before ``[metric] entry`` existed scores as ``metric.py:score`` (SKY-738)."""
    assert parse_constraints(_METRIC_ENTRY_BASE).metric.entry == "metric.py:score"
    assert MetricSpec().entry == "metric.py:score"


@pytest.mark.parametrize(
    ("line", "entry"),
    [
        (b'entry = "eval/metric.py:grade"', "eval/metric.py:grade"),
        (b'entry = ["bash", "eval/metric.sh"]', ("bash", "eval/metric.sh")),
        (b'entry = ["./eval/metric.sh"]', ("./eval/metric.sh",)),
        (
            b'entry = ["node", "eval/metric.mjs", "--strict"]',
            ("node", "eval/metric.mjs", "--strict"),
        ),
    ],
)
def test_metric_entry_reads_a_python_function_or_a_command(
    line: bytes, entry: str | tuple[str, ...]
) -> None:
    """``[metric] entry`` takes ``"path.py:function"`` or a command list (SKY-738)."""
    assert parse_constraints(_METRIC_ENTRY_BASE + line + b"\n").metric.entry == entry


@pytest.mark.parametrize(
    "line",
    [
        b"entry = 3",
        b'entry = "metric.py"',
        b"entry = []",
        b'entry = [""]',
        b"entry = [1]",
        b"entry = {}",
    ],
)
def test_any_other_metric_entry_fails_with_one_message_that_shows_both_forms(line: bytes) -> None:
    """Every malformed value gets the same message, which names the two valid forms."""
    with pytest.raises(ConstraintsError) as caught:
        parse_constraints(_METRIC_ENTRY_BASE + line + b"\n")

    assert (caught.value.section, caught.value.key) == ("metric", "entry")
    assert '"path/to/file.py:function"' in str(caught.value)
    assert "command list" in str(caught.value)


def test_a_command_metric_entry_must_run_a_metric_file() -> None:
    """Only the ``[metric] files`` reach the metric box, so the command must run one of them."""
    with pytest.raises(
        ConstraintsError, match=re.escape("runs no file from [metric] files")
    ) as caught:
        parse_constraints(_METRIC_ENTRY_BASE + b'entry = ["bash", "metric.sh"]\n')
    assert caught.value.key == "entry"


def test_a_command_metric_entry_needs_a_run_section() -> None:
    """A command metric scores the ``[run]`` output, so a target-only contract is refused."""
    raw = (
        b'version = 1\n[target.a]\nentry = "a.py:f"\n[metric]\nfiles = ["eval"]\n'
        b'entry = ["bash", "eval/m.sh"]\n'
    )
    with pytest.raises(ConstraintsError, match=re.escape("has no [run] section")) as caught:
        parse_constraints(raw)
    assert (caught.value.section, caught.value.key) == ("metric", "entry")


@pytest.mark.parametrize(
    ("line", "direction"),
    [
        (b"", "maximize"),
        (b'direction = "maximize"\n', "maximize"),
        (b'direction = "minimize"\n', "minimize"),
    ],
)
def test_the_metric_direction_defaults_to_maximize(line: bytes, direction: str) -> None:
    """A file without ``[metric] direction`` keeps the higher-is-better default (SKY-750)."""
    constraints = parse_constraints(
        b"version = 1\n[metric]\n" + line + b'[run]\nentry = "src/app.py:run"\n'
    )

    assert constraints.metric.direction == direction


@pytest.mark.parametrize("value", [b'"lower"', b'"Minimize"', b"1", b'["minimize"]'])
def test_a_bad_metric_direction_names_both_values(value: bytes) -> None:
    """Only the two values parse, and the message names both (SKY-750)."""
    raw = b"version = 1\n[metric]\ndirection = " + value + b'\n[run]\nentry = "src/app.py:run"\n'

    with pytest.raises(
        ConstraintsError, match=r'\[metric\] direction must be "maximize" or "minimize"'
    ) as caught:
        parse_constraints(raw)
    assert (caught.value.section, caught.value.key) == ("metric", "direction")


def test_metric_scores_gives_each_named_score_its_direction() -> None:
    """``[metric.scores]`` names a direction for each score (SKY-775).

    The table is optional and empty by default.
    """
    run = b'[run]\nentry = "run.py:main"\n'
    constraints = parse_constraints(
        b'version = 1\n[metric]\ndirection = "maximize"\n[metric.scores]\ncost_usd = "minimize"\n'
        b'latency_ms = "minimize"\n"rouge.l" = "maximize"\n' + run
    )

    assert constraints.metric.scores == {
        "cost_usd": "minimize",
        "latency_ms": "minimize",
        "rouge.l": "maximize",
    }
    assert parse_constraints(b"version = 1\n" + run).metric.scores == {}


@pytest.mark.parametrize(
    ("raw", "message", "section", "key"),
    [
        (
            b'[metric.scores]\ncost = "lower"\n',
            r'\[metric.scores\] cost must be "maximize" or "minimize"\.',
            "metric.scores",
            "cost",
        ),
        (
            b"[metric.scores]\ncost = 1\n",
            r'\[metric.scores\] cost must be "maximize" or "minimize"',
            "metric.scores",
            "cost",
        ),
        (b'[metric.scores]\n"" = "minimize"\n', "empty score name", "metric.scores", None),
        (
            b'[metric.scores]\nrouge.l = "minimize"\n',
            r"\[metric.scores\] rouge is a table\. Quote a score name that has a dot, such as"
            r' "rouge\.l" = "minimize"\.',
            "metric.scores",
            "rouge",
        ),
        (
            b'[metric]\nscores = "minimize"\n',
            r"\[metric.scores\] must be a table of at most 50",
            "metric",
            "scores",
        ),
    ],
)
def test_a_bad_metric_scores_entry_fails_with_its_section_and_key(
    raw: bytes, message: str, section: str, key: str | None
) -> None:
    """A bad ``[metric.scores]`` entry fails at its setting (SKY-775).

    This covers a wrong direction, an empty or unquoted dotted name, or a non-table.
    """
    with pytest.raises(ConstraintsError, match=message) as caught:
        parse_constraints(b"version = 1\n" + raw + b'[run]\nentry = "run.py:main"\n')
    assert (caught.value.section, caught.value.key) == (section, key)


def test_metric_scores_holds_at_most_the_name_cap() -> None:
    """``[metric.scores]`` is capped at 50 names, like ``[outcome.require]`` (SKY-775)."""
    names = "".join(f's{index} = "minimize"\n' for index in range(51)).encode()

    with pytest.raises(ConstraintsError, match="at most 50 score names"):
        parse_constraints(
            b"version = 1\n[metric.scores]\n" + names + b'[run]\nentry = "run.py:main"\n'
        )


@pytest.mark.parametrize(
    ("line", "setup"),
    [
        (b"", None),
        (b'setup = "go build -o metric ./cmd/metric"\n', "go build -o metric ./cmd/metric"),
    ],
)
def test_the_metric_setup_is_one_command_or_none(line: bytes, setup: str | None) -> None:
    """``[metric] setup`` parses as one command; without it, nothing builds (SKY-740)."""
    raw = b'version = 1\n[metric]\nfiles = ["eval"]\n' + line + b'[run]\nentry = "src/app.py:run"\n'

    assert parse_constraints(raw).metric.setup == setup


@pytest.mark.parametrize(
    "value", [b"1", b'["cargo", "build"]', b'""', b'"   "', b'"' + b"x" * 301 + b'"']
)
def test_a_bad_metric_setup_fails_with_the_setup_command_limit(value: bytes) -> None:
    """A bad ``[metric] setup`` fails with one message (SKY-740).

    Another type, a blank text or a text over the ``[setup] command`` limit fails.
    """
    raw = b"version = 1\n[metric]\nsetup = " + value + b'\n[run]\nentry = "src/app.py:run"\n'

    with pytest.raises(
        ConstraintsError, match=r"\[metric\] setup must be text of 1 to 300 characters"
    ) as caught:
        parse_constraints(raw)
    assert (caught.value.section, caught.value.key) == ("metric", "setup")


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1",
        "10.0.0.5:443",
        "*.10.0.0.5",
        "::1",
        "[::1]",
        "[::1]:443",
        "fd00::1",
        "localhost",
        "LOCALHOST",
        "localhost:8000",
        "*.localhost",
        "api.localhost",
        "metadata.google.internal",
        "*.internal",
        "*.corp.internal:443",
        "printer.local",
        "*.svc.cluster.local",
        "intranet",
        "intranet:8080",
        "*.com",
        "169.254.169.254.nip.io",
        "*.10.0.0.5.sslip.io:443",
        "0x7f.1",
        "example.123",
        "*.example.123:443",
        "2130706433",
    ],
)
def test_a_private_network_host_fails_with_a_reason(host: str) -> None:
    """A ``network`` host fails the public-host rules of a service url (SKY-879).

    The check runs after the ``*.`` prefix and the ``:port`` are removed.

    Args:
        host: A host that names an internal address or no public domain.
    """
    raw = f'version = 1\n[run]\nentry = "run.py:main"\nnetwork = ["{host}"]\n'.encode()

    with pytest.raises(ConstraintsError, match=r"\[run\] network entry ") as caught:
        parse_constraints(raw)
    assert (caught.value.section, caught.value.key) == ("run", "network")


@pytest.mark.parametrize("label", ["[proposer]", "[metric]", "[target.s]"])
def test_every_role_refuses_a_private_network_host(label: str) -> None:
    """Each role's ``network`` gets the same public-host rules (SKY-879).

    Args:
        label: The table under test.
    """
    entry = 'entry = "s.py:f"\n' if label == "[target.s]" else ""
    raw = (
        f'version = 1\n[run]\nentry = "run.py:main"\n{label}\n{entry}network = ["localhost"]\n'
    ).encode()

    with pytest.raises(ConstraintsError, match=rf"{re.escape(label)} network entry 'localhost'"):
        parse_constraints(raw)


def test_a_public_network_host_with_a_wildcard_or_a_port_is_kept() -> None:
    """A public host passes with a ``*.`` prefix or a ``:port`` (SKY-879)."""
    raw = (
        b'version = 1\n[run]\nentry = "run.py:main"\n'
        b'network = ["api.example.com", "*.example.com", "api.example.com:8443", "*.co.uk:443"]\n'
    )

    assert parse_constraints(raw).run_role.network == (
        "api.example.com",
        "*.example.com",
        "api.example.com:8443",
        "*.co.uk:443",
    )


_SETUP_CONTROL_CHARS = [
    r"\u0000",
    r"\n",
    r"\t",
    r"\u001f",
    r"\u007f",
    r"\u0085",
    r"\u061c",
    r"\u200e",
    r"\u202e",
    r"\u2066",
]


@pytest.mark.parametrize("char", _SETUP_CONTROL_CHARS)
@pytest.mark.parametrize(
    ("section", "key", "head", "tail"),
    [
        ("setup", "command", "", _RUN.decode()),
        ("metric", "setup", "", _RUN.decode()),
    ],
)
def test_a_setup_command_with_a_control_character_fails(
    section: str, key: str, head: str, tail: str, char: str
) -> None:
    """``[setup] command`` and ``[metric] setup`` refuse a control character (SKY-879).

    A NUL makes ``Popen`` fail later, and a newline or a bidi control hides what runs.

    Args:
        section: The table under test.
        key: The setting under test.
        head: TOML before the table.
        tail: TOML after the table.
        char: A TOML escape of a control character.
    """
    raw = f'version = 1\n{head}[{section}]\n{key} = "pip install{char} -r x.txt"\n{tail}'.encode()

    with pytest.raises(
        ConstraintsError, match=rf"\[{section}\] {key} must be one command without control"
    ) as caught:
        parse_constraints(raw)
    assert (caught.value.section, caught.value.key) == (section, key)


@pytest.mark.parametrize("section", ["setup", "metric"])
def test_a_setup_command_with_a_zwj_is_kept(section: str) -> None:
    """A ZWJ stays legal in a setup command (SKY-879).

    Args:
        section: The table under test.
    """
    key = "command" if section == "setup" else "setup"
    raw = f'version = 1\n[{section}]\n{key} = "npm ci \\u200d"\n'.encode() + _RUN

    constraints = parse_constraints(raw)
    command = constraints.setup_command if section == "setup" else constraints.metric.setup
    assert command == "npm ci \u200d"


@pytest.mark.parametrize("char", _SETUP_CONTROL_CHARS)
@pytest.mark.parametrize("index", [0, 1, 2])
@pytest.mark.parametrize("label", ["[run]", "[metric]", "[target.s]"])
def test_a_command_entry_with_a_control_character_in_any_part_fails(
    label: str, index: int, char: str
) -> None:
    """Every part of a command-list ``entry`` refuses a control character (SKY-879).

    Args:
        label: The table under test.
        index: The part that holds the control character.
        char: A TOML escape of a control character.
    """
    parts = ['"node"', '"run.js"', '"--fast"']
    parts[index] = f'"{parts[index][1:-1]}{char}"'
    entry = f"entry = [{', '.join(parts)}]\n"
    if label == "[metric]":
        raw = f'version = 1\n[metric]\nfiles = ["run.js"]\n{entry}' + _RUN.decode()
    elif label == "[run]":
        raw = f"version = 1\n[run]\n{entry}"
    else:
        raw = f"version = 1\n[target.s]\n{entry}"

    with pytest.raises(ConstraintsError, match=rf"{re.escape(label)} entry must be") as caught:
        parse_constraints(raw.encode())
    assert caught.value.key == "entry"


def test_the_compose_file_is_protected_when_it_is_set() -> None:
    """``effective_environment`` protects the ``[sandbox] compose`` file (SKY-879).

    A version that rewrites it could change the services beside the scorer.
    """
    with_compose = parse_constraints(_COMPOSE)
    without = parse_constraints(b"version = 1\n" + _RUN)

    protected = effective_environment(
        with_compose, approved_editable=["."], approved_setup=None
    ).protected_paths
    plain = effective_environment(
        without, approved_editable=["."], approved_setup=None
    ).protected_paths

    assert "compose.yaml" in protected
    assert plain == (CONSTRAINTS_FILE,)


def test_an_editable_compose_file_alone_leaves_nothing_to_change() -> None:
    """When the Compose file is the only editable path, the run fails before it starts (SKY-879)."""
    constraints = parse_constraints(_COMPOSE)

    with pytest.raises(ConstraintsError, match="protects every editable path"):
        effective_environment(constraints, approved_editable=["compose.yaml"], approved_setup=None)


def _errors(raw: bytes) -> list[tuple[int | None, str | None, str | None, str]]:
    """Parse ``raw``, which must fail, and return each error as (line, section, key, message).

    Args:
        raw: The ascent.toml bytes.

    Returns:
        The errors in the order of the check.
    """
    with pytest.raises(ConstraintsError) as error:
        parse_constraints(raw)
    assert all(d.level == ERROR and d.file == CONSTRAINTS_FILE for d in error.value.errors)
    return [(d.line, d.section, d.key, d.message) for d in error.value.errors]


def test_one_check_reports_a_mistake_in_each_of_three_sections() -> None:
    """Three mistakes in three sections give three errors; the error itself is the first one."""
    raw = (
        b'version = 1\n[run]\nentry = "run.py:main"\nvcpus = 3\n'
        b'[paths]\neditable = ["src/"]\n[metrc]\n'
    )

    with pytest.raises(ConstraintsError) as error:
        parse_constraints(raw)

    assert [(d.line, d.section, d.key, d.message) for d in error.value.errors] == [
        (
            7,
            "metrc",
            None,
            "ascent.toml: [metrc] is not a supported section. Did you mean 'metric'?",
        ),
        (
            6,
            "paths",
            "editable",
            "ascent.toml: 'src/' in [paths] editable must be written 'src': '/' between"
            " folders, and no space or '/' at the start or the end.",
        ),
        (4, "run", "vcpus", "ascent.toml: [run] vcpus must be 1 or an even number from 2 to 32."),
    ]
    first = error.value.errors[0]
    assert (str(error.value), error.value.section, error.value.key) == (
        first.message,
        first.section,
        first.key,
    )


def test_one_check_reports_two_mistakes_in_one_section() -> None:
    """Two bad values in ``[run]`` give two errors, each at the line of its key."""
    raw = b'version = 1\n[run]\nentry = "run.py:main"\nvcpus = 3\ntimeout = -1\n'

    assert _errors(raw) == [
        (
            5,
            "run",
            "timeout",
            "ascent.toml: [run] timeout must be a positive number of seconds for each case.",
        ),
        (4, "run", "vcpus", "ascent.toml: [run] vcpus must be 1 or an even number from 2 to 32."),
    ]


def test_one_check_reports_a_section_mistake_and_a_rule_across_sections() -> None:
    """A bad value in ``[metric]`` and a metric with nothing to judge are two errors."""
    raw = b'version = 1\n[metric]\nentry = "m.py:score"\nvcpus = 3\n'

    errors = _errors(raw)

    assert [error[:3] for error in errors] == [(4, "metric", "vcpus"), (2, "metric", None)]
    assert errors[1][3].startswith("ascent.toml: [metric] has nothing to judge.")


def test_the_errors_come_in_the_same_order_every_time() -> None:
    """The order of the errors depends only on the file, so two checks give the same list."""
    raw = (
        b'version = 1\n[zzz]\n[aaa]\n[run]\nentry = "run.py:main"\nvcpus = 3\n'
        b"timeout = -1\nbeta = 1\nalpha = 2\n"
    )

    first = _errors(raw)

    assert _errors(raw) == first
    assert [error[1:3] for error in first] == [
        ("zzz", None),
        ("aaa", None),
        ("run", "alpha"),
        ("run", "beta"),
        ("run", "timeout"),
        ("run", "vcpus"),
    ]


def test_an_error_points_to_its_key_then_its_header_then_no_line() -> None:
    """The line is the key's line; the header's line when the key is absent; else none."""
    assert _errors(b"version = 1\n\n[run]\ntimeout = 5\n") == [
        (
            3,
            "run",
            "entry",
            'ascent.toml: [run] entry is missing. Name the function ("path/to/file.py:function")'
            ' or the command (["pytest", "-q"]) that runs the candidate for each case.',
        )
    ]
    assert _errors(b'[run]\nentry = "run.py:main"\n') == [
        (
            None,
            None,
            "version",
            "ascent.toml: version is missing. Put version = 1 at the top of the file, before any"
            " section.",
        )
    ]


def test_a_misspelled_key_gives_one_error_with_a_suggestion() -> None:
    """``entri`` names the nearest key, and the missing ``entry`` is not a second error."""
    raw = (
        b'version = 1\n[target.plan]\nentri = "p.py:f"\n'
        b'[services.maps]\nurl = "https://maps.example.com"\nheader = {}\n'
    )

    errors = _errors(raw)

    assert [error[:3] for error in errors] == [
        (6, "services.maps", "header"),
        (3, "target.plan", "entri"),
    ]
    assert errors[0][3].endswith("Did you mean 'headers'?")
    assert errors[1][3] == (
        "ascent.toml: [target.plan] entri is not a supported setting. Did you mean 'entry'?"
    )


def test_a_service_with_a_bad_url_gives_no_error_in_the_role_that_uses_it() -> None:
    """The role names a declared service, so only the service's own url fails."""
    raw = (
        b'version = 1\n[run]\nentry = "run.py:main"\nservices = ["maps"]\n'
        b'[services.maps]\nurl = "http://maps.example.com"\n'
    )

    assert _errors(raw) == [
        (6, "services.maps", "url", "ascent.toml: [services.maps] url must be an https:// address.")
    ]


@pytest.mark.parametrize(
    ("setting", "message"),
    [
        (
            b'[setup]\ncommand = " pip install x "\n',
            "ascent.toml: [setup] command must not start or end with a space or a line break."
            " Write 'pip install x'.",
        ),
        (
            b'[paths]\neditable = ["src\\\\lib"]\n',
            "ascent.toml: 'src\\lib' in [paths] editable must be written 'src/lib': '/' between"
            " folders, and no space or '/' at the start or the end.",
        ),
        (
            b'[paths]\neditable = [" src"]\n',
            "ascent.toml: ' src' in [paths] editable must be written 'src': '/' between folders,"
            " and no space or '/' at the start or the end.",
        ),
        (
            b'[paths]\neditable = ["lib", "src", "lib"]\n',
            "ascent.toml: [paths] editable holds 'lib' more than once. List each value once.",
        ),
        (
            b'[proposer]\nentry = ["node", "agent.js"]\nnetwork = ["API.example.com"]\n',
            "ascent.toml: [proposer] network entry 'API.example.com' must be in lower case. Write"
            " 'api.example.com'.",
        ),
        (
            b'[proposer]\nentry = ["node", "agent.js"]\n'
            b'network = ["a.example.com", "a.example.com"]\n',
            "ascent.toml: [proposer] network holds 'a.example.com' more than once. List each"
            " value once.",
        ),
    ],
    ids=["setup-spaces", "backslash", "leading-space", "duplicate-path", "upper-host", "dup-host"],
)
def test_a_value_not_in_its_one_form_is_refused(setting: bytes, message: str) -> None:
    """The parser does not convert a value, so each other form fails and names the one form."""
    raw = b'version = 1\n[run]\nentry = "run.py:main"\n' + setting

    assert [error[3] for error in _errors(raw)] == [message]


def test_a_bad_list_item_does_not_hide_a_duplicate() -> None:
    """Each item of a list is checked, then the valid items are checked for duplicates."""
    raw = b'version = 1\n[run]\nentry = "run.py:main"\n[paths]\neditable = ["/x", "a", "a"]\n'

    assert [error[3] for error in _errors(raw)] == [
        "ascent.toml: '/x' in [paths] editable must be relative and stay inside the repository.",
        "ascent.toml: [paths] editable holds 'a' more than once. List each value once.",
    ]


def test_reading_the_snapshot_reports_every_mistake_in_the_named_files(tmp_path: Path) -> None:
    """A missing MCP file, two bad servers and a missing rule file give four errors."""
    raw = (
        b'version = 1\n[run]\nentry = "run.py:main"\nmcp = "run/.mcp.json"\n'
        b'[metric]\nillegal = "rules.md"\n[target.plan]\nentry = "p.py:f"\n'
        b'mcp = "plan/.mcp.json"\n'
    )
    servers = (
        b'{"mcpServers": {"a": {"type": "HTTP", "url": "https://a.example.com"},'
        b' "b": {"urll": "https://b.example.com"}}}'
    )

    with pytest.raises(ConstraintsError) as error:
        _read(tmp_path, raw, {"plan/.mcp.json": servers})

    plan = "ascent.toml: [target.plan] mcp file 'plan/.mcp.json': server"
    assert [(d.line, d.section, d.key, d.message) for d in error.value.errors] == [
        (
            4,
            "run",
            "mcp",
            "ascent.toml: [run] mcp names 'run/.mcp.json', but the repository has no such file.",
        ),
        (9, "target.plan", "mcp", f"{plan} 'a' type must be http, streamable-http or sse."),
        (
            9,
            "target.plan",
            "mcp",
            f"{plan} 'b' urll is not a supported setting for an http server. Did you mean 'url'?",
        ),
        (
            6,
            "metric",
            "illegal",
            "ascent.toml: [metric] illegal names 'rules.md', but the repository has no such file.",
        ),
    ]


def test_a_valid_file_has_no_warnings() -> None:
    """No check gives a warning yet, so a valid file gives none."""
    assert parse_constraints(b'version = 1\n[run]\nentry = "run.py:main"\n').warnings == ()


def test_a_diagnostic_is_an_error_in_ascent_toml_by_default() -> None:
    """A diagnostic names the contract file, and has no place until the check adds one."""
    assert Diagnostic(level=ERROR, message="m") == Diagnostic(
        level="error", file="ascent.toml", line=None, section=None, key=None, message="m"
    )


def test_a_long_hostile_header_line_is_scanned_in_linear_time() -> None:
    """A line like an unclosed header with long runs of spaces does not hang the line scan."""
    # 30000 spaces on each side keep the file under the 64 KiB limit.
    hostile = "[" + " " * 30000 + "x" + " " * 30000
    raw = f'version = 1\n[run]\nentry = "run.py:main"\nvcpus = 3\nnote = """\n{hostile}\n"""\n'

    start = time.monotonic()
    with pytest.raises(ConstraintsError) as caught:
        parse_constraints(raw.encode())
    # The scan skips a multi-line string, so the header patterns are timed on the line too.
    assert _header_parts(hostile) is None
    assert _header_parts("[" + hostile) is None

    assert time.monotonic() - start < 1
    assert {(e.line, e.key) for e in caught.value.errors} == {(4, "vcpus"), (5, "note")}


_VALID_RUN = b'version = 1\n[run]\nentry = "run.py:main"\n'


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        (
            b'version = 1\n[rn]\nentry = "run.py:main"\n[metric]\nentry = "m.py:score"\n',
            (2, "rn", None, "ascent.toml: [rn] is not a supported section. Did you mean 'run'?"),
        ),
        (
            b'version = 1\n[targt.plan]\nentry = "p.py:plan"\n',
            (
                2,
                "targt",
                None,
                "ascent.toml: [targt] is not a supported section. Did you mean 'target'?",
            ),
        ),
        (
            _VALID_RUN + b'services = ["maps"]\n[servics.maps]\nurl = "https://api.example.com"\n',
            (
                5,
                "servics",
                None,
                "ascent.toml: [servics] is not a supported section. Did you mean 'services'?",
            ),
        ),
    ],
)
def test_a_misspelled_section_gives_no_follow_on_error(raw: bytes, error: tuple) -> None:
    """A misspelled [run], [target] or [services] table counts as present for later rules."""
    assert _errors(raw) == [error]


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        (
            _VALID_RUN + b'[data]\ncase = "cases.jsonl"\n',
            (
                5,
                "data",
                "case",
                "ascent.toml: [data] case is not a supported setting. Did you mean 'cases'?",
            ),
        ),
        (
            _VALID_RUN + b'[proposer]\nentri = ["node", "a.js"]\nsetup = ["npm", "ci"]\n',
            (
                5,
                "proposer",
                "entri",
                "ascent.toml: [proposer] entri is not a supported setting. Did you mean 'entry'?",
            ),
        ),
        (
            b'versio = 1\n[run]\nentry = "run.py:main"\n',
            (
                1,
                "versio",
                None,
                "ascent.toml: [versio] is not a supported section. Did you mean 'version'?",
            ),
        ),
    ],
)
def test_a_misspelled_required_key_gives_no_missing_error(raw: bytes, error: tuple) -> None:
    """A misspelled cases, proposer entry or version key gives one error that names the key."""
    assert _errors(raw) == [error]


@pytest.mark.parametrize(
    ("raw", "line"),
    [(_VALID_RUN + b"[[foo]]\nvcpus = 3\n", 4), (b"version = 1\nfoo = 1\n" + _RUN, 2)],
    ids=["array", "value"],
)
def test_an_unknown_top_level_value_keeps_the_unknown_section_error(raw: bytes, line: int) -> None:
    """foo = 1 and [[foo]] keep the text and place of an unknown section, so callers see no change.

    The keys under [[foo]] do not count under [run].

    Args:
        raw: The ascent.toml bytes.
        line: The line of foo.
    """
    assert _errors(raw) == [(line, "foo", None, "ascent.toml: [foo] is not a supported section.")]


def test_proposer_setup_text_with_no_entry_also_needs_entry() -> None:
    """A proposer setup of the wrong type still gets the error that it needs an entry."""
    assert [message for *_, message in _errors(_VALID_RUN + b'[proposer]\nsetup = "npm ci"\n')] == [
        'ascent.toml: [proposer] setup must be a command list such as ["node", "my-agent.js"].',
        "ascent.toml: [proposer] setup needs [proposer] entry. setup prepares your own proposer"
        " command; add entry, or remove setup to use the runner's own agent.",
    ]


@pytest.mark.parametrize(
    ("entry", "fixed"),
    [
        ("./run.py:main", "run.py:main"),
        ("src\\\\run.py:main", "src/run.py:main"),
        (" run.py:main", "run.py:main"),
    ],
)
def test_an_entry_path_in_another_form_names_the_valid_form(entry: str, fixed: str) -> None:
    """An entry path with ./, a backslash or a space at the start names its one valid form."""
    raw = f'version = 1\n[run]\nentry = "{entry}"\n'.encode()
    assert _errors(raw) == [
        (
            3,
            "run",
            "entry",
            'ascent.toml: [run] entry must be "path/to/file.py:function" for a Python function,'
            f' or a command list such as ["node", "planner.js"]. Write \'{fixed}\'.',
        )
    ]


def test_an_entry_outside_the_repository_names_no_valid_form() -> None:
    """An entry path that leaves the repository gets only the general entry error."""
    message = _errors(b'version = 1\n[run]\nentry = "../run.py:main"\n')[0][3]
    assert "Write" not in message


def test_a_section_with_only_subtables_gets_the_line_of_its_first_subtable() -> None:
    """An error on [metric] gets the line of [metric.scores] when there is no [metric] header."""
    errors = _errors(b"version = 1\n[metric.scores]\nx = 1\n")
    assert [(line, section) for line, section, *_ in errors if section == "metric"] == [
        (2, "metric")
    ]


def test_the_write_hint_quotes_a_value_with_single_quotes() -> None:
    """The text and host hints use single quotes, as the path hints do."""
    raw = _VALID_RUN + b"[setup]\ncommand = \" echo 'hi'\"\n"
    assert _errors(raw)[0][3].endswith("Write 'echo 'hi''.")
    raw = _VALID_RUN + b'network = ["API.example.com"]\n'
    assert _errors(raw)[0][3].endswith("Write 'api.example.com'.")


def test_a_stage_with_an_error_still_gets_the_hidden_file_rule() -> None:
    """A bad vcpus does not hide that the stage's illegal file is inside the hidden metric files."""
    raw = (
        b'version = 1\n[target.p]\nentry = "p.py:plan"\nvcpus = 3\nillegal = "m/rules.md"\n'
        b'[metric]\nfiles = ["m"]\n'
    )
    assert [(line, key) for line, _, key, _ in _errors(raw)] == [(4, "vcpus"), (5, "illegal")]
    assert "inside the hidden scoring files" in _errors(raw)[1][3]


def test_a_service_with_an_error_still_gets_the_one_host_rule() -> None:
    """A bad header name does not hide that a valid header sends a secret to a second host."""
    raw = _VALID_RUN + (
        b'[services.a]\nurl = "https://a.example.com"\n'
        b'headers = { "bad name" = "x", X-Key = "${K}" }\n'
        b'[services.b]\nurl = "https://b.example.com"\nheaders = { X-Key = "${K}" }\n'
    )
    assert [(line, section, key) for line, section, key, _ in _errors(raw)] == [
        (6, "services.a", "headers"),
        (7, "services.b", None),
    ]
    assert _errors(raw)[1][3].startswith("ascent.toml: ${K} goes to a.example.com and")


def test_a_service_with_a_bad_url_gives_no_second_host_error() -> None:
    """A service whose url has an error is not a second host for its secret."""
    raw = _VALID_RUN + (
        b'[services.a]\nurl = "ftp://a.example.com"\nheaders = { X-Key = "${K}" }\n'
        b'[services.b]\nurl = "https://b.example.com"\nheaders = { X-Key = "${K}" }\n'
    )
    assert [(section, key) for _, section, key, _ in _errors(raw)] == [("services.a", "url")]


def test_a_line_inside_a_multi_line_value_is_not_a_header_or_a_key() -> None:
    """Lines inside a multi-line array or string do not move the line of a later key."""
    raw = (
        b'version = 1\n[run]\nentry = [\n["x"]\n]\nnote = """\ntimeout = 1\n[metric]\n"""\n'
        b"timeout = -1\n"
    )
    assert [(line, section, key) for line, section, key, _ in _errors(raw)] == [
        (6, "run", "note"),
        (3, "run", "entry"),
        (10, "run", "timeout"),
    ]


def test_a_quoted_key_with_an_escape_gets_its_own_line() -> None:
    """A quoted key such as "a\\u202eb" is decoded before the scan looks up its line."""
    raw = _VALID_RUN + b'"a\\u202eb" = 1\n'
    assert [(line, section, key) for line, section, key, _ in _errors(raw)] == [
        (4, "run", "a\u202eb")
    ]


@pytest.mark.parametrize(
    "extra",
    [
        b'[proposer]\nillegal = ".optimize/exploits/rules.md"\n',
        b'[run]\nentry = ".optimize/exploits/run.py:main"\n',
    ],
    ids=["proposer-illegal", "run-entry"],
)
def test_an_invalid_exploits_gives_no_error_for_the_default_folder(extra: bytes) -> None:
    """An invalid [metric] exploits does not hide the default folder from other settings."""
    run = b"" if extra.startswith(b"[run]") else b'[run]\nentry = "run.py:main"\n'
    raw = b"version = 1\n" + run + extra + b'[metric]\nexploits = "../mine/"\n'
    assert [(section, key) for _, section, key, _ in _errors(raw)] == [("metric", "exploits")]


def test_each_command_path_through_a_link_gets_its_own_error(tmp_path: Path) -> None:
    """An entry and a setup that both go through a link give one error each."""
    raw = (
        b'version = 1\n[run]\nentry = "run.py:main"\n[proposer]\n'
        b'entry = ["node", "a.js"]\nsetup = ["sh", "b.sh"]\n'
    )
    archive = tmp_path / "tree.tgz"
    with tarfile.open(archive, "w:gz") as packed:
        info = tarfile.TarInfo(CONSTRAINTS_FILE)
        info.size = len(raw)
        packed.addfile(info, io.BytesIO(raw))
        for name in ("a.js", "b.sh"):
            info = tarfile.TarInfo(name)
            info.type, info.linkname = tarfile.SYMTYPE, f"real/{name}"
            packed.addfile(info)

    with pytest.raises(ConstraintsError) as caught:
        read_constraints(archive)

    assert [(d.line, d.section, d.key) for d in caught.value.errors] == [
        (5, "proposer", "entry"),
        (6, "proposer", "setup"),
    ]


def test_a_bad_mcp_server_does_not_skip_the_secret_receiver_check(tmp_path: Path) -> None:
    """The valid servers of the MCP files stay, so a secret sent to two hosts is still found."""
    raw = (
        b'version = 1\n[run]\nentry = "run.py:main"\nmcp = ".mcp.json"\n'
        b'[proposer]\nentry = ["node", "a.js"]\nmcp = "agent/.mcp.json"\n'
        b'[services.s]\nurl = "https://a.example.com"\nheaders = { X-Key = "${K}" }\n'
    )
    run = b'{"mcpServers": {"b": {"url": "https://b.example.com", "headers": {"X-Key": "${K}"}}}}'
    proposer = b'{"mcpServers": {"p": {"type": "HTTP", "url": "https://p.example.com"}}}'
    archive = _archive(
        tmp_path,
        {CONSTRAINTS_FILE: raw, "a.js": b"", ".mcp.json": run, "agent/.mcp.json": proposer},
    )

    with pytest.raises(ConstraintsError) as caught:
        read_constraints(archive)

    errors = caught.value.errors
    assert [(d.line, d.section, d.key) for d in errors] == [
        (7, "proposer", "mcp"),
        (4, "run", "mcp"),
    ]
    assert errors[1].message.startswith("ascent.toml: ${K} goes to")


def test_a_unicode_line_separator_in_a_comment_does_not_move_a_later_line() -> None:
    """TOML ends a line only at a newline, so U+2028 inside a comment starts no new line."""
    raw = _VALID_RUN + "# a\u2028b\u2029c\x85d\ntimeout = -1\n".encode()
    assert [(line, section, key) for line, section, key, _ in _errors(raw)] == [
        (5, "run", "timeout")
    ]


def test_a_quoted_key_with_an_escaped_quote_gets_its_own_line() -> None:
    """A double-quoted key such as "a\\"b" does not end at its escaped quote."""
    raw = _VALID_RUN + b'# one\n"a\\"b" = 1\n'
    assert [(line, section, key) for line, section, key, _ in _errors(raw)] == [(5, "run", 'a"b')]


def test_many_errors_under_many_subtable_parents_get_their_lines_fast() -> None:
    """Each error finds the first subtable of its section with one lookup, not a scan of headers."""
    text = _VALID_RUN.decode() + "".join(f"[{number}.y]\n" for number in range(9000))
    errors = [
        Diagnostic(level=ERROR, file=CONSTRAINTS_FILE, section=str(number), key=None, message="x")
        for number in range(9000)
    ]
    started = time.perf_counter()
    found = _with_lines(errors, text)
    # The scan of every header for each error took about 1.9 s here.
    assert time.perf_counter() - started < 0.3
    assert [error.line for error in found[:2]] + [found[-1].line] == [4, 5, 9003]


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (b'[outcome]\nrequire.acc = 0.9\nrequire.f1 = "x"\n', (6, "outcome.require", "f1")),
        (b'[target]\nplan.entry = "p.py:f"\nplan.vcpus = 3\n', (6, "target.plan", "vcpus")),
        (b'[target]\nplan.entry = "p.py:f"\n"plan" . \'vcpus\' = 3\n', (6, "target.plan", "vcpus")),
    ],
    ids=["require", "target", "quoted"],
)
def test_a_dotted_key_gets_the_line_of_its_last_part(body: bytes, error: tuple) -> None:
    """require.f1 = "x" is the f1 key of [outcome.require], not the require key of [outcome].

    Args:
        body: The sections after [run].
        error: The expected line, section and key.
    """
    assert [(line, section, key) for line, section, key, _ in _errors(_VALID_RUN + body)] == [error]


def test_each_bad_line_of_the_cases_file_gets_its_own_error(tmp_path: Path) -> None:
    """Two lines that are not cases give two errors, and no "holds no cases" error."""
    raw = _VALID_RUN + b'[data]\ncases = "c.jsonl"\n'
    archive = _archive(tmp_path, {CONSTRAINTS_FILE: raw, "c.jsonl": b"bad\nalso bad\n"})

    with pytest.raises(ConstraintsError) as caught:
        read_constraints(archive)

    assert [(d.line, d.message) for d in caught.value.errors] == [
        (
            5,
            f"ascent.toml: line {number} of 'c.jsonl' ([data] cases) is not a case. Write each"
            ' case on one line as a JSON object {"input": ..., "expected": ...}; "expected" is'
            " optional.",
        )
        for number in (1, 2)
    ]


def test_a_cases_file_of_bad_lines_reports_only_the_first_hundred(tmp_path: Path) -> None:
    """A large file of bad lines gives 100 line errors and one that says more are left out."""
    raw = _VALID_RUN + b'[data]\ncases = "c.jsonl"\n'
    archive = _archive(tmp_path, {CONSTRAINTS_FILE: raw, "c.jsonl": b"bad\n" * 5000})

    with pytest.raises(ConstraintsError) as caught:
        read_constraints(archive)

    errors = caught.value.errors
    assert len(errors) == 101
    assert "line 100 of" in errors[99].message
    assert "more than 100 lines that are not cases" in errors[100].message


def test_each_stray_line_of_a_rule_file_gets_its_own_error(tmp_path: Path) -> None:
    """Two lines outside a bullet give two errors, and no "holds no rules" error."""
    raw = _VALID_RUN + b'illegal = "r.md"\n'
    archive = _archive(tmp_path, {CONSTRAINTS_FILE: raw, "r.md": b"stray one\n\nstray two\n"})

    with pytest.raises(ConstraintsError) as caught:
        read_constraints(archive)

    assert [(d.line, d.section, d.key) for d in caught.value.errors] == [(4, "run", "illegal")] * 2
    assert ["line 1 of" in d.message for d in caught.value.errors] == [True, False]
    assert "line 3 of" in caught.value.errors[1].message


def test_a_bad_mcp_file_that_two_roles_name_gets_one_error(tmp_path: Path) -> None:
    """A shared MCP file is read once, so its error appears once, at the first setting."""
    raw = (
        b'version = 1\n[proposer]\nentry = ["node", "a.js"]\nmcp = ".mcp.json"\n'
        b'[run]\nentry = "run.py:main"\nmcp = ".mcp.json"\n'
    )
    mcp = b'{"mcpServers": {"m": {"type": "HTTP", "url": "https://a.example.com/mcp"}}}'
    archive = _archive(tmp_path, {CONSTRAINTS_FILE: raw, "a.js": b"", ".mcp.json": mcp})

    with pytest.raises(ConstraintsError) as caught:
        read_constraints(archive)

    assert [(d.line, d.section, d.key) for d in caught.value.errors] == [(4, "proposer", "mcp")]


def test_a_good_mcp_file_that_two_roles_name_gives_both_its_servers(tmp_path: Path) -> None:
    """Each role that names a shared MCP file gets its servers."""
    raw = (
        b'version = 1\n[proposer]\nentry = ["node", "a.js"]\nmcp = ".mcp.json"\n'
        b'[run]\nentry = "run.py:main"\nmcp = ".mcp.json"\n'
    )
    mcp = b'{"mcpServers": {"m": {"url": "https://a.example.com/mcp"}}}'
    constraints = read_constraints(
        _archive(tmp_path, {CONSTRAINTS_FILE: raw, "a.js": b"", ".mcp.json": mcp})
    )
    assert constraints is not None

    assert constraints.proposer.mcp_servers == constraints.run_role.mcp_servers
    assert [server.name for server in constraints.run_role.mcp_servers] == ["m"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            b'version = 1\n[run]\nentry = "run.py:main"\n[paths]\nprotected = [".", "b/"]\n',
            [
                (5, "paths", "protected", "'b/' in [paths] protected must be written 'b'"),
                (5, "paths", "protected", "[paths] protected cannot protect the whole repository."),
            ],
        ),
        (
            _VALID_RUN + b'[metric]\nfiles = [".", "x/"]\n',
            [
                (5, "metric", "files", "'x/' in [metric] files must be written 'x'"),
                (4, "metric", None, "[metric] cannot name the whole repository."),
            ],
        ),
        (
            _VALID_RUN + b'services = ["nope", 5]\n',
            [
                (4, "run", "services", "[run] services must be text of 1 to 100 characters."),
                (4, "run", "services", "[run] services names 'nope', but the file has no"),
            ],
        ),
        (
            b'version = 1\n[run]\nentry = ["metric/x.sh"]\ntimeout = -1\n'
            b'[metric]\nfiles = ["metric"]\n',
            [
                (4, "run", "timeout", "[run] timeout must be a positive number"),
                (3, "run", "entry", "[run] entry names 'metric/x.sh', which is inside the hidden"),
            ],
        ),
        (
            _VALID_RUN + b'network = ["10.0.0.1", "a.com", "a.com"]\n',
            [
                (4, "run", "network", "[run] network entry '10.0.0.1' must name a public host"),
                (4, "run", "network", "[run] network holds 'a.com' more than once."),
            ],
        ),
    ],
    ids=["protected", "metric-files", "services", "run-timeout", "network"],
)
def test_one_bad_list_item_hides_no_check_of_the_other_items(
    raw: bytes, expected: list[tuple[int, str, str | None, str]]
) -> None:
    """A bad item or a bad timeout keeps the valid values, so their own checks still run."""
    errors = _errors(raw)

    assert [(line, section, key) for line, section, key, _ in errors] == [
        (line, section, key) for line, section, key, _ in expected
    ]
    assert all(part in message for (*_, message), (*_, part) in zip(errors, expected, strict=True))


def test_a_list_of_only_bad_editable_paths_gets_no_empty_list_error() -> None:
    """Every path of editable is bad, so each path gets its error and the list no second one."""
    errors = _errors(_VALID_RUN + b'[paths]\neditable = ["a/", "/b"]\n')

    assert [(line, key) for line, _, key, _ in errors] == [(5, "editable"), (5, "editable")]
    assert not any("is empty" in message for *_, message in errors)


def test_a_version_table_gets_only_the_type_error() -> None:
    """[version] is a version of the wrong type, not a missing version."""
    assert _errors(b'[version]\n[run]\nentry = "run.py:main"\n') == [
        (1, None, "version", "ascent.toml: version {} is not supported; use version = 1.")
    ]


def test_a_quoted_header_part_with_a_bracket_keeps_its_lines() -> None:
    """A header such as [target."a]b"] is read with its quotes, so its keys keep their section."""
    errors = _errors(_VALID_RUN + b'[target."a]b"]\nentry = "s.py:main"\nvcpus = 3\n')

    assert [(line, section, key) for line, section, key, _ in errors] == [
        (4, "target.a]b", None),
        (6, "target.a]b", "vcpus"),
    ]


@pytest.mark.parametrize(
    "line",
    ['[target."a]b"', '[target."a]b"] x', '[[target."a]b"]', '["a" "b"]', "[ ]"],
)
def test_a_line_that_only_looks_like_a_header_is_no_header(line: str) -> None:
    """A header must close, and only a comment may follow it."""
    assert _header_parts(line) is None


def test_a_header_line_gives_its_decoded_parts() -> None:
    """Quoted parts are decoded, and a [[name]] array is a header too."""
    assert _header_parts(' [ target . "a]b" ] # note') == ["target", "a]b"]
    assert _header_parts("[[tool.x]]") == ["tool", "x"]
    assert _header_parts('["a\\u0062"]') == ["ab"]


def test_a_rule_file_of_many_bad_lines_reports_only_the_first_ones(tmp_path: Path) -> None:
    """A rule file of 300 stray lines gives 100 line errors and one error that says so."""
    raw = _VALID_RUN + b'illegal = "r.md"\n'
    archive = _archive(tmp_path, {CONSTRAINTS_FILE: raw, "r.md": b"x\n" * 300})

    with pytest.raises(ConstraintsError) as caught:
        read_constraints(archive)

    messages = [d.message for d in caught.value.errors]
    assert len(messages) == 101
    assert all("is not part of a top-level bullet" in message for message in messages[:100])
    assert messages[-1] == (
        "ascent.toml: 'r.md' ([run] illegal) has more than 100 errors; only the first 100 are"
        " shown."
    )


def test_one_check_reports_at_most_500_errors(tmp_path: Path) -> None:
    """Six rule files of bad lines give 606 errors; the check shows 500 and counts the rest."""
    raw = (
        _VALID_RUN
        + b'illegal = "r0.md"\n'
        + b"".join(
            f'[target.s{n}]\nentry = "s.py:main"\nillegal = "r{n}.md"\n'.encode()
            for n in range(1, 6)
        )
    )
    files = {CONSTRAINTS_FILE: raw} | {f"r{n}.md": b"x\n" * 300 for n in range(6)}

    with pytest.raises(ConstraintsError) as caught:
        read_constraints(_archive(tmp_path, files))

    errors = caught.value.errors
    assert len(errors) == 501
    assert errors[-1] == Diagnostic(
        level=ERROR,
        message="ascent.toml: 106 more errors are not shown. Fix the errors above and check again.",
    )


def test_the_named_files_are_checked_only_when_ascent_toml_has_no_error(tmp_path: Path) -> None:
    """With an error in ascent.toml, a missing rule file gets no error until the file is fixed."""
    raw = _VALID_RUN + b'illegal = "missing.md"\nvcpus = 3\n'

    with pytest.raises(ConstraintsError) as caught:
        read_constraints(_archive(tmp_path, {CONSTRAINTS_FILE: raw}))
    assert [(d.line, d.key) for d in caught.value.errors] == [(5, "vcpus")]

    fixed = _VALID_RUN + b'illegal = "missing.md"\n'
    with pytest.raises(ConstraintsError) as caught:
        read_constraints(_archive(tmp_path, {CONSTRAINTS_FILE: fixed}))
    assert [(d.line, d.key) for d in caught.value.errors] == [(4, "illegal")]


def test_a_repeated_metric_file_does_not_skip_the_entry_check() -> None:
    """A repeated path is a valid path, so a command entry that runs no metric file still fails."""
    raw = _VALID_RUN + b'[metric]\nfiles = ["m.sh", "m.sh"]\nentry = ["bash", "x.sh"]\n'

    errors = _errors(raw)

    assert [(line, key) for line, _, key, _ in errors] == [(5, "files"), (6, "entry")]
    assert "[metric] files holds 'm.sh' more than once." in errors[0][3]
    assert "[metric] entry ['bash', 'x.sh'] runs no file from [metric] files." in errors[1][3]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            b'version = 1\nservices = 1\n[run]\nentry = "run.py:main"\nservices = ["maps"]\n',
            (2, None, "services", "ascent.toml: services must be a [services] table."),
        ),
        (
            b'version = 1\nservics = 1\n[run]\nentry = "run.py:main"\nservices = ["maps"]\n',
            (
                2,
                "servics",
                None,
                "ascent.toml: [servics] is not a supported section. Did you mean 'services'?",
            ),
        ),
        (
            b'version = 1\nrn = 1\n[metric]\nfiles = ["m.py"]\n',
            (2, "rn", None, "ascent.toml: [rn] is not a supported section. Did you mean 'run'?"),
        ),
        (
            b'version = 1\ntargt = 1\n[metric]\nfiles = ["m.py"]\n',
            (
                2,
                "targt",
                None,
                "ascent.toml: [targt] is not a supported section. Did you mean 'target'?",
            ),
        ),
        (
            b'version = 1\ntarget = 1\n[metric]\nfiles = ["m.py"]\n',
            (2, None, "target", "ascent.toml: target must be a [target] table."),
        ),
        (
            b'version = 1\nrun = 1\n[metric]\nfiles = ["m.py"]\n',
            (2, None, "run", "ascent.toml: run must be a [run] table."),
        ),
        (
            b'version = 1\ndata = 1\n[run]\nentry = "run.py:main"\n[metric]\nfiles = ["m.py"]\n',
            (2, None, "data", "ascent.toml: data must be a [data] table."),
        ),
    ],
    ids=["services", "servics", "rn", "targt", "target", "run", "data"],
)
def test_a_section_that_is_not_a_table_gives_no_follow_on_error(
    raw: bytes, expected: tuple[int, str | None, str | None, str]
) -> None:
    """A top-level value that is not a table gets its own error, and the rules that read it none."""
    assert _errors(raw) == [expected]


@pytest.mark.parametrize("kind", ["STDIO", "Stdio"])
def test_a_stdio_type_in_any_case_gets_the_stdio_advice(tmp_path: Path, kind: str) -> None:
    """A stdio type not in lower case still fails, with the advice for a stdio server."""
    server = b'{"type": "' + kind.encode() + b'", "url": "https://a.example.com/mcp"}'

    for legacy_forms in (False, True):
        with pytest.raises(ConstraintsError) as error:
            read_constraints(_archive(tmp_path, _mcp_files(server)), legacy_forms=legacy_forms)

        assert str(error.value) == (
            "ascent.toml: [run] mcp file 'roles/.mcp.json': server 'm' is a stdio server (command,"
            ' args, env). Only http servers are supported now; give it a "url" and put each'
            ' secret in "headers" as ${NAME}.'
        )
        assert len(error.value.errors) == 1


# Each form that the older Skynet reader accepted and normalized (SKY-760): the
# ascent.toml text after the [run] section, and the field it fills.
_LEGACY = {
    "setup-spaces": (b'[setup]\ncommand = "  pip install x  "\n', "setup_command", "pip install x"),
    "setup-line-break": (
        b'[setup]\ncommand = "pip install x\\n"\n',
        "setup_command",
        "pip install x",
    ),
    "metric-setup": (b'[metric]\nsetup = " make "\n', "metric.setup", "make"),
    "path-spaces": (b'[paths]\neditable = [" src "]\n', "editable_paths", ("src",)),
    "path-backslash": (b'[paths]\neditable = ["src\\\\a"]\n', "editable_paths", ("src/a",)),
    "path-trailing-slash": (b'[paths]\neditable = ["src/"]\n', "editable_paths", ("src",)),
    "protected-trailing-slash": (
        b'[paths]\nprotected = ["eval/"]\n',
        "protected_paths",
        ("eval",),
    ),
    "metric-files-trailing-slash": (
        b'[metric]\nfiles = ["scoring/"]\n',
        "metric.files",
        ("scoring",),
    ),
    "upper-host": (b'network = ["API.Example.com"]\n', "run_role.network", ("api.example.com",)),
    "setup-lines": (
        b'[setup]\ncommand = """\npip install x\nnpm ci\n"""\n',
        "setup_command",
        "pip install x\nnpm ci",
    ),
    "setup-tab": (b'[setup]\ncommand = "pip\\tinstall x"\n', "setup_command", "pip\tinstall x"),
    "metric-setup-lines": (
        b'[metric]\nsetup = """\nmake\nmake test\n"""\n',
        "metric.setup",
        "make\nmake test",
    ),
    "metric-entry-control": (
        b'[metric]\nfiles = ["m.sh"]\nentry = ["./m.sh", "a\\tb"]\n',
        "metric.entry",
        ("./m.sh", "a\tb"),
    ),
    "editable-repeat": (b'[paths]\neditable = ["src", "src"]\n', "editable_paths", ("src",)),
    "editable-repeat-slash": (
        b'[paths]\neditable = ["src", "src/"]\n',
        "editable_paths",
        ("src",),
    ),
    "protected-repeat-backslash": (
        b"[paths]\nprotected = ['a\\b', 'a/b']\n",
        "protected_paths",
        ("a/b",),
    ),
    "metric-files-repeat": (
        b'[metric]\nfiles = ["m.py", "m.py/"]\n',
        "metric.files",
        ("m.py",),
    ),
    "network-repeat": (
        b'network = ["API.example.com", "api.example.com"]\n',
        "run_role.network",
        ("api.example.com",),
    ),
    "services-repeat": (
        b'services = ["svc", "svc"]\n[services.svc]\nurl = "https://svc.example.com"\n',
        "run_role.services",
        ("svc",),
    ),
    "services-spaces": (
        b'services = [" svc"]\n[services.svc]\nurl = "https://svc.example.com"\n',
        "run_role.services",
        ("svc",),
    ),
}


# The start of the one error that the default gives for each old form, after "ascent.toml: ".
_LEGACY_ERRORS = {
    "editable-repeat": "[paths] editable holds 'src' more than once",
    "editable-repeat-slash": "'src/' in [paths] editable must be written 'src'",
    "metric-entry-control": '[metric] entry must be "path/to/file.py:function"',
    "metric-files-repeat": "'m.py/' in [metric] files must be written 'm.py'",
    "metric-files-trailing-slash": "'scoring/' in [metric] files must be written 'scoring'",
    "metric-setup": "[metric] setup must not start or end",
    "metric-setup-lines": "[metric] setup must not start or end",
    "network-repeat": "[run] network entry 'API.example.com' must be in lower case",
    "path-backslash": "'src\\a' in [paths] editable must be written 'src/a'",
    "path-spaces": "' src ' in [paths] editable must be written 'src'",
    "path-trailing-slash": "'src/' in [paths] editable must be written 'src'",
    "protected-repeat-backslash": "'a\\b' in [paths] protected must be written 'a/b'",
    "protected-trailing-slash": "'eval/' in [paths] protected must be written 'eval'",
    "services-repeat": "[run] services holds 'svc' more than once",
    "services-spaces": "[run] services must not start or end",
    "setup-line-break": "[setup] command must not start or end",
    "setup-lines": "[setup] command must not start or end",
    "setup-spaces": "[setup] command must not start or end",
    "setup-tab": "[setup] command must be one command without control characters",
    "upper-host": "[run] network entry 'API.Example.com' must be in lower case",
}


def _field(constraints: RepoConstraints, name: str) -> object:
    """Return a field of the proposal named by a dotted path, such as ``metric.setup``."""
    value: object = constraints
    for part in name.split("."):
        value = getattr(value, part)
    return value


@pytest.mark.parametrize("form", sorted(_LEGACY))
def test_legacy_forms_normalize_each_old_form(form: str) -> None:
    """With legacy_forms, each old form is read the way the older reader normalized it."""
    setting, name, expected = _LEGACY[form]
    raw = _VALID_RUN + setting

    assert _field(parse_constraints(raw, legacy_forms=True), name) == expected


@pytest.mark.parametrize("form", sorted(_LEGACY))
def test_the_default_still_refuses_each_old_form(form: str) -> None:
    """Without legacy_forms, each old form still fails, as before."""
    raw = _VALID_RUN + _LEGACY[form][0]

    for kwargs in ({}, {"legacy_forms": False}):
        with pytest.raises(ConstraintsError) as error:
            parse_constraints(raw, **kwargs)
        assert len(error.value.errors) == 1
        assert error.value.errors[0].message.startswith(f"ascent.toml: {_LEGACY_ERRORS[form]}")


def test_legacy_forms_keep_every_other_rule() -> None:
    """legacy_forms cleans only the old forms; each other error still fails."""
    raw = _VALID_RUN + (
        b'network = ["https://api.example.com"]\n'
        b'[paths]\neditable = ["/abs", "src/", "src"]\nprotected = ["a*"]\n'
    )

    with pytest.raises(ConstraintsError) as error:
        parse_constraints(raw, legacy_forms=True)

    assert sorted(d.message for d in error.value.errors) == [
        "ascent.toml: '/abs' in [paths] editable must be relative and stay inside the repository.",
        "ascent.toml: 'a*' in [paths] protected looks like a pattern. Patterns are not supported;"
        " name the files or folders.",
        "ascent.toml: [run] network entry 'https://api.example.com' must be a host name such as"
        " api.example.com, not a URL. Use network = [] for no network.",
    ]


def test_legacy_forms_clean_the_path_part_of_an_entry() -> None:
    """With legacy_forms, the path of a Python entry is cleaned, as the older reader did."""
    raw = b"version = 1\n[run]\nentry = ' src\\run.py:main'\n"

    assert parse_constraints(raw, legacy_forms=True).run_entry == "src/run.py:main"
    with pytest.raises(ConstraintsError, match="Write 'src/run.py:main'"):
        parse_constraints(raw)


def test_legacy_forms_clean_the_paths_of_the_named_files(tmp_path: Path) -> None:
    """With legacy_forms, read_constraints reads each named file from its cleaned path."""
    raw = (
        b"version = 1\ninstructions = ' docs\\intent.md '\n"
        b"[run]\nentry = \"run.py:main\"\nmcp = 'roles\\.mcp.json'\nillegal = 'docs/rules.md/'\n"
        b"[data]\ncases = ' data\\cases.jsonl'\n"
        b"[sandbox]\ncompose = 'deploy/compose.yml/'\n"
    )
    archive = _archive(
        tmp_path,
        {
            CONSTRAINTS_FILE: raw,
            "docs/intent.md": b"Keep the reply format.\n",
            "roles/.mcp.json": b'{"mcpServers": {"m": {"type": "HTTP",'
            b' "url": "https://a.example.com/mcp"}}}',
            "docs/rules.md": b"- Do not call the network.\n",
            "data/cases.jsonl": b'{"input": 1}\n',
            "deploy/compose.yml": b"services: {}\n",
        },
    )

    constraints = read_constraints(archive, legacy_forms=True, compose_parser=lambda text: ("db",))

    assert constraints is not None
    assert constraints.instructions_file == "docs/intent.md"
    assert constraints.intent == "Keep the reply format."
    assert constraints.run_role.mcp == "roles/.mcp.json"
    assert constraints.run_role.mcp_servers == (
        McpServer(name="m", url="https://a.example.com/mcp", headers={}),
    )
    assert constraints.run_role.illegal_file == "docs/rules.md"
    assert constraints.run_role.illegal == ("Do not call the network.",)
    assert constraints.cases_file == "data/cases.jsonl"
    assert constraints.cases == ({"input": 1},)
    assert constraints.compose_file == "deploy/compose.yml"
    assert constraints.compose_services == ("db",)
    with pytest.raises(ConstraintsError) as error:
        read_constraints(archive, compose_parser=lambda text: ("db",))
    assert len(error.value.errors) == 5


@pytest.mark.parametrize("host", ["localhost", "10.0.0.1:8080", "127.0.0.1", "LOCALHOST"])
def test_legacy_forms_still_refuse_a_network_host_that_is_not_public(host: str) -> None:
    """The one difference from the older reader: a non-public network host fails in both modes.

    The network list comes from the repository, so an internal host would let a run reach it.
    """
    raw = _VALID_RUN + b'network = ["' + host.encode() + b'"]\n'

    for legacy_forms in (False, True):
        with pytest.raises(ConstraintsError, match="must name a public host"):
            parse_constraints(raw, legacy_forms=legacy_forms)


@pytest.mark.parametrize("legacy_forms", [False, True])
def test_a_network_host_that_is_not_public_is_named_as_written(legacy_forms: bool) -> None:
    """The public-host error quotes the entry as the file writes it, also under legacy_forms."""
    raw = _VALID_RUN + b'network = ["LOCALHOST"]\n'

    with pytest.raises(ConstraintsError) as error:
        parse_constraints(raw, legacy_forms=legacy_forms)

    assert [d.message for d in error.value.errors] == [
        "ascent.toml: [run] network entry 'LOCALHOST' must name a public host such as"
        " api.example.com, not an IP address or localhost."
    ]


@pytest.mark.parametrize(
    ("setting", "message"),
    [
        (
            b'[setup]\ncommand = "' + b"x" * 300 + b'   "\n',
            "[setup] command must be text of 1 to 300 characters.",
        ),
        (
            b'[metric]\nsetup = "' + b"x" * 300 + b'   "\n',
            "[metric] setup must be text of 1 to 300 characters.",
        ),
        (
            b'services = ["' + b"s" * 100 + b' "]\n',
            "[run] services must be text of 1 to 100 characters.",
        ),
    ],
)
def test_legacy_forms_check_the_length_before_the_strip(setting: bytes, message: str) -> None:
    """With legacy_forms, the limit applies to the raw value, as in the older reader."""
    with pytest.raises(ConstraintsError) as error:
        parse_constraints(_VALID_RUN + setting, legacy_forms=True)

    assert [d.message for d in error.value.errors] == [f"ascent.toml: {message}"]


def test_legacy_forms_check_the_host_before_the_lower_case() -> None:
    """A non-ASCII letter that lowers to ASCII, such as the Kelvin sign, still fails."""
    raw = _VALID_RUN + 'network = ["\u212aexample.com"]\n'.encode()

    with pytest.raises(ConstraintsError, match="must be a host name"):
        parse_constraints(raw, legacy_forms=True)


def test_legacy_forms_end_with_a_call_that_fails() -> None:
    """A legacy call that raises leaves the next default call strict."""
    with pytest.raises(ConstraintsError):
        parse_constraints(_VALID_RUN + b'[paths]\neditable = ["/abs"]\n', legacy_forms=True)

    with pytest.raises(ConstraintsError, match="must be written 'src'"):
        parse_constraints(_VALID_RUN + b'[paths]\neditable = ["src/"]\n')


def test_legacy_forms_end_with_the_call() -> None:
    """The option lasts for one call only, so a later default call is strict again."""
    raw = _VALID_RUN + b'[paths]\neditable = ["src/"]\n'

    parse_constraints(raw, legacy_forms=True)

    with pytest.raises(ConstraintsError, match="must be written 'src'"):
        parse_constraints(raw)


def test_read_constraints_ends_legacy_forms_with_the_call(tmp_path: Path) -> None:
    """read_constraints resets the option after a legacy call that succeeds or raises."""
    (tmp_path / "good").mkdir()
    (tmp_path / "bad").mkdir()
    good = _archive(
        tmp_path / "good", {CONSTRAINTS_FILE: _VALID_RUN + b'[paths]\neditable = ["src/"]\n'}
    )
    bad = _archive(
        tmp_path / "bad", {CONSTRAINTS_FILE: _VALID_RUN + b'[paths]\neditable = ["/abs"]\n'}
    )

    read_constraints(good, legacy_forms=True)
    with pytest.raises(ConstraintsError, match="must be written 'src'"):
        read_constraints(good)

    with pytest.raises(ConstraintsError):
        read_constraints(bad, legacy_forms=True)
    with pytest.raises(ConstraintsError, match="must be written 'src'"):
        read_constraints(good)


@pytest.mark.parametrize("key", ["entry", "setup"])
def test_legacy_forms_still_refuse_a_control_character_in_a_proposer_command(key: str) -> None:
    """With legacy_forms, [proposer] entry and setup still refuse a control character."""
    entry = "" if key == "entry" else 'entry = ["node", "agent.js"]\n'
    raw = _VALID_RUN + f'[proposer]\n{entry}{key} = ["node", "a\\tb"]\n'.encode()

    with pytest.raises(ConstraintsError, match=rf"\[proposer\] {key} must be a command list"):
        parse_constraints(raw, legacy_forms=True)


def test_legacy_forms_give_the_same_proposal_for_a_file_in_its_one_form() -> None:
    """A file already in its one form reads the same with or without legacy_forms."""
    raw = _CFCA + _RUN

    assert parse_constraints(raw, legacy_forms=True) == parse_constraints(raw)


@pytest.mark.parametrize("kind", ["HTTP", "Streamable-HTTP", "SSE"])
def test_legacy_forms_match_an_mcp_type_in_any_case(tmp_path: Path, kind: str) -> None:
    """With legacy_forms, read_constraints matches the type of an MCP server in any case."""
    server = b'{"type": "' + kind.encode() + b'", "url": "https://a.example.com/mcp"}'

    constraints = read_constraints(_archive(tmp_path, _mcp_files(server)), legacy_forms=True)

    assert constraints is not None
    assert constraints.run_role.mcp_servers == (
        McpServer(name="m", url="https://a.example.com/mcp", headers={}),
    )


def test_read_constraints_passes_legacy_forms_to_the_toml_check(tmp_path: Path) -> None:
    """read_constraints with legacy_forms also reads the old forms of ascent.toml."""
    raw = _VALID_RUN + b'[paths]\neditable = ["src/"]\n'
    archive = _archive(tmp_path, {CONSTRAINTS_FILE: raw})

    constraints = read_constraints(archive, legacy_forms=True)

    assert constraints is not None
    assert constraints.editable_paths == ("src",)
    with pytest.raises(ConstraintsError, match="must be written 'src'"):
        read_constraints(archive)


_OWN_OPTIMIZER = (
    b'version = 1\n[run]\nentry = "run.py:main"\n'
    b'[optimizer]\nentry = ["python", "opt/optimizer.py"]\n'
)


def test_the_optimizer_entry_is_read_and_its_files_are_protected(tmp_path: Path) -> None:
    """``[optimizer] entry`` is a command list, and no version can rewrite it (SKY-1294).

    Args:
        tmp_path: Folder for the packed snapshot.
    """
    constraints = _read(tmp_path, _OWN_OPTIMIZER, {"opt/optimizer.py": b"# optimizer\n"})
    assert constraints is not None

    environment = effective_environment(constraints, approved_editable=["."], approved_setup=None)

    assert constraints.optimizer_entry == ("python", "opt/optimizer.py")
    assert constraints.optimizer_command_files == ("opt/optimizer.py",)
    assert constraints.proposer_command_files == ()
    assert environment.protected_paths == (CONSTRAINTS_FILE, "opt/optimizer.py")
    assert environment.notes == (
        "The contract file names an optimizer command: python opt/optimizer.py",
    )


def test_a_contract_without_an_optimizer_keeps_the_runners_own() -> None:
    """With no ``[optimizer]``, the entry is ``None`` and the environment does not change."""
    constraints = parse_constraints(_CFCA + _RUN)

    assert constraints.optimizer_entry is None
    assert constraints.optimizer_command_files == ()


@pytest.mark.parametrize("value", ['"python optimizer.py"', "[]", '[""]', '["python", 1]', "1"])
def test_an_optimizer_entry_that_is_not_a_command_list_fails(value: str) -> None:
    """``[optimizer] entry`` takes only a list of non-empty strings.

    Args:
        value: The TOML value of entry.
    """
    raw = b'version = 1\n[run]\nentry = "run.py:main"\n[optimizer]\nentry = ' + value.encode()
    with pytest.raises(ConstraintsError, match=r"\[optimizer\] entry must be a command list"):
        parse_constraints(raw + b"\n")


def test_an_unknown_optimizer_key_fails() -> None:
    """``[optimizer]`` has only ``entry``, so a typo is an error, not a silent default."""
    with pytest.raises(ConstraintsError, match="optimizer"):
        parse_constraints(_OWN_OPTIMIZER + b'setup = ["pip", "install", "x"]\n')


def test_an_optimizer_entry_through_a_link_fails(tmp_path: Path) -> None:
    """A link would leave the real optimizer file open to a version.

    Args:
        tmp_path: Folder for the packed snapshot.
    """
    raw = b'version = 1\n[run]\nentry = "run.py:main"\n[optimizer]\nentry = ["python", "opt.py"]\n'
    archive = _archive(
        tmp_path,
        {CONSTRAINTS_FILE: raw, "real.py": b"# real\n"},
        link="real.py",
        link_name="opt.py",
    )
    with pytest.raises(
        ConstraintsError, match=r"\[optimizer\] entry names 'opt.py'.*the optimizer"
    ):
        read_constraints(archive)


def test_an_editable_path_that_only_the_optimizer_protects_names_the_optimizer(
    tmp_path: Path,
) -> None:
    """The error blames ``[optimizer] entry`` and its files.

    Args:
        tmp_path: Folder for the packed snapshot.
    """
    constraints = _read(tmp_path, _OWN_OPTIMIZER, {"opt/optimizer.py": b"# optimizer\n"})
    assert constraints is not None

    with pytest.raises(
        ConstraintsError, match=r"the files that \[optimizer\] entry name \(opt/optimizer.py\)"
    ) as caught:
        effective_environment(
            constraints, approved_editable=["opt/optimizer.py"], approved_setup=None
        )

    assert (caught.value.section, caught.value.key) == ("optimizer", "entry")


def test_the_proposer_and_optimizer_files_are_both_protected(tmp_path: Path) -> None:
    """Both commands keep their files out of reach of a version.

    Args:
        tmp_path: Folder for the packed snapshot.
    """
    raw = _OWN_OPTIMIZER + b'[proposer]\nentry = ["node", "agent/run.js"]\n'
    files = {"opt/optimizer.py": b"# optimizer\n", "agent/run.js": b"// agent"}
    constraints = _read(tmp_path, raw, files)
    assert constraints is not None

    environment = effective_environment(constraints, approved_editable=["."], approved_setup=None)

    assert environment.protected_paths == (CONSTRAINTS_FILE, "agent/run.js", "opt/optimizer.py")
    with pytest.raises(
        ConstraintsError,
        match=r"\[proposer\] entry and setup, and \[optimizer\] entry name",
    ):
        effective_environment(
            constraints, approved_editable=["agent/run.js", "opt/optimizer.py"], approved_setup=None
        )

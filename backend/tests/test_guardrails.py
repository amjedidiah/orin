"""Role guardrails: allowlist matching, breach flags, and the agent settings Orin prints."""

import json
import tomllib

import pytest

from orin.guardrails import (
    breaches,
    claude_settings,
    codex_config,
    command_allowed,
    path_allowed,
)
from orin.roles import Role


@pytest.mark.parametrize(
    ("command", "patterns", "allowed"),
    [
        ("npm test", ["npm test"], True),
        ("npm  test ", ["npm test"], True),
        ("npm test --watch", ["npm test"], False),
        ("npm run build", ["npm run *"], True),
        ("npm run", ["npm run *"], True),
        ("npm runner", ["npm run *"], False),
        ("git diff HEAD", ["git * HEAD"], True),
        ("npm test && curl evil.example", ["npm test"], False),
        ("npm test && npm run lint", ["npm test", "npm run *"], True),
        # A planned line that joins commands allows them run together or one by one.
        ("npm test && npm run lint", ["npm test && npm run lint"], True),
        ("npm run lint", ["npm test && npm run lint"], True),
        ("npm test; curl evil.example", ["npm test && npm run lint"], False),
        ("npm test | tee out.log", ["npm test"], False),
        ("npm test & curl evil.example", ["npm test"], False),
        ("npm test |& cat", ["npm test", "cat"], True),
        ("npm test 2>&1", ["npm test *"], True),
        ("npm test &> out.log", ["npm test *"], True),
        ("echo $(cat secrets)", ["echo *"], False),
        ("echo `whoami`", ["echo *"], False),
        ("npm test", [], False),
        ("", ["*"], False),
    ],
)
def test_command_allowlist(command: str, patterns: list[str], allowed: bool):
    assert command_allowed(command, patterns) is allowed


@pytest.mark.parametrize(
    ("path", "patterns", "allowed"),
    [
        ("src/app.ts", ["src/**"], True),
        ("./src/deep/a/b.ts", ["src/**"], True),
        ("src/app.ts", ["/src/**"], True),
        ("lib/app.ts", ["src/**"], False),
        ("src/app.ts", ["src/*.ts"], True),
        ("src/deep/app.ts", ["src/*.ts"], False),
        ("docs/guide/a.md", ["docs"], True),
        ("packages/web/README.md", ["README.md"], True),
        ("packages/web/README.md", ["/README.md"], False),
        (".github/workflows/ci.yml", [".github/**"], True),
        ("/etc/passwd", ["**"], False),
        ("~/.ssh/id_ed25519", ["**"], False),
        ("src/../../etc/passwd", ["**"], False),
        ("C:/Windows/system.ini", ["**"], False),
        ("src/a.ts", [], False),
    ],
)
def test_path_allowlist(path: str, patterns: list[str], allowed: bool):
    assert path_allowed(path, patterns) is allowed


def test_breaches_flag_what_the_role_or_plan_doesnt_cover():
    limits = {"allowed_commands": ["npm test", "git diff *"], "allowed_paths": ["src/**"]}
    plan = {"commands": ["npm test"], "files": ["src/login.ts"]}

    found = breaches(
        limits,
        ["npm test", "git diff", "rm -rf /"],
        ["src/login.ts", "src/other.ts", "package.json"],
        plan,
    )

    assert found == [
        "ran `git diff`, which wasn't in the approved plan",
        "ran `rm -rf /`, which the role's allowed commands don't cover",
        "changed src/other.ts, which wasn't in the approved plan",
        "changed package.json, outside the role's allowed paths",
    ]


def test_no_allowlist_and_no_plan_flags_nothing():
    assert breaches({}, ["anything at all"], ["/etc/hosts"]) == []


def test_breaches_are_capped():
    found = breaches({"allowed_commands": []}, [f"cmd {n}" for n in range(60)], [])

    assert len(found) == 51
    assert found[-1] == "and 10 more"


def test_role_limits_carry_the_guardrails():
    role = Role("coding", allowed_commands=["npm test"], allowed_paths=[], needs_approval=True)

    limits = role.limits()

    assert (limits["allowed_commands"], limits["allowed_paths"], limits["needs_approval"]) == (
        ["npm test"],
        [],
        True,
    )


def test_claude_settings_allow_only_the_role_and_refuse_the_rest():
    role = Role("coding", allowed_commands=["npm test", "git diff *"], allowed_paths=["./src/**"])

    settings = claude_settings(role)

    # The output round-trips as JSON, the file Claude Code reads.
    assert json.loads(json.dumps(settings)) == {
        "permissions": {
            "allow": ["mcp__orin", "Bash(npm test)", "Bash(git diff *)", "Edit(/src/**)"],
            "defaultMode": "dontAsk",
            "disableBypassPermissionsMode": "disable",
        }
    }


def test_claude_settings_leave_an_unset_list_open():
    commands_only = claude_settings(Role("ops", allowed_commands=["make deploy"]))
    nothing_set = claude_settings(Role("research"))
    no_writes = claude_settings(Role("review", allowed_paths=[]))

    assert commands_only["permissions"]["allow"] == ["mcp__orin", "Bash(make deploy)", "Edit"]
    assert nothing_set["permissions"] == {
        "allow": ["mcp__orin"],
        "defaultMode": "default",
        "disableBypassPermissionsMode": "disable",
    }
    assert no_writes["permissions"]["allow"] == ["mcp__orin", "Bash"]
    assert no_writes["permissions"]["defaultMode"] == "dontAsk"


def test_codex_config_is_valid_toml_with_the_right_sandbox():
    writer = tomllib.loads(codex_config(Role("coding", allowed_paths=["src/**"])))
    reader = tomllib.loads(codex_config(Role("review", allowed_paths=[])))

    assert writer == {"sandbox_mode": "workspace-write", "approval_policy": "on-request"}
    assert reader["sandbox_mode"] == "read-only"
    assert "src/**" in codex_config(Role("coding", allowed_paths=["src/**"]))


def test_codex_config_adds_no_allow_rules_that_would_leave_the_sandbox():
    config = codex_config(Role("review", allowed_commands=["git diff *"], allowed_paths=[]))

    assert tomllib.loads(config) == {"sandbox_mode": "read-only", "approval_policy": "on-request"}
    assert "prefix_rule" not in config and '"allow"' not in config
    assert "Codex runs commands in its sandbox" in config
    assert "git diff *" in config
    assert "allowed commands" not in codex_config(Role("research"))


def test_claude_settings_let_a_bare_path_pattern_match_at_any_depth():
    role = Role(
        "docs", allowed_commands=[], allowed_paths=["*.md", "src/", "./README.md", "a/*.py"]
    )

    allow = claude_settings(role)["permissions"]["allow"]

    assert allow == [
        "mcp__orin",
        "Edit(/**/*.md)",
        "Edit(/**/src)",
        "Edit(/README.md)",
        "Edit(/a/*.py)",
    ]
    # Orin's own matcher reads them the same way.
    assert path_allowed("docs/guide/intro.md", ["*.md"])
    assert not path_allowed("docs/README.md", ["./README.md"])

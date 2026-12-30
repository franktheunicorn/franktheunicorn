"""Pydantic models for operator and per-project YAML configuration."""

from __future__ import annotations

import logging
import re
import shlex
from collections.abc import Collection
from pathlib import PurePath
from typing import Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    ValidationInfo,
    field_validator,
    model_validator,
)

from franktheunicorn.config.schema import GITHUB_NAME_PATTERN, KNOWN_GOVERNANCE_VALUES

KNOWN_FORGE_TYPES: frozenset[str] = frozenset({"github", "gitea", "forgejo", "gitlab"})

_DEFAULT_FORGE_BASE_URLS: dict[str, str] = {
    "github": "https://api.github.com",
    "gitlab": "https://gitlab.com",
    "forgejo": "https://codeberg.org",
}

logger = logging.getLogger(__name__)


_KNOWN_REMOTE_MODES: frozenset[str] = frozenset({"local", "ssh"})
#: How a remote command is handed to ``ssh_command``. See
#: ``RemoteExecutionConfig.command_mode``.
_KNOWN_COMMAND_MODES: frozenset[str] = frozenset({"auto", "argv", "stdin"})

#: Model for the claude agent-CLI reviewer. Every PR gets a full-diff pass whose
#: output is parsed, not read, then filtered through anti-patterns and dedup —
#: not work for the reasoning tier. An alias, not a pinned ID, so it doesn't rot.
CLAUDE_CLI_DEFAULT_MODEL = "sonnet"


class RemoteExecutionConfig(BaseModel):
    """Where to execute a CLI review tool — locally or on a remote SSH host.

    When ``mode == "ssh"``, the worker SSHs to ``host`` and clones the
    project's git repo into ``remote_workspace_dir`` (one path per
    owner/repo) before invoking the CLI there. Subsequent runs ``git fetch``
    instead of re-cloning. The remote host is responsible for having the
    CLI tool installed and any required credentials.
    """

    mode: str = "local"
    host: str = ""
    # Optional TCP port. 0 means "no -p flag" (use ssh's default / ~/.ssh/config).
    # When set, emitted as ``-p <port>`` in the ssh argv.
    port: int = 0
    user: str = ""
    ssh_key_path: str = ""
    ssh_extra_args: list[str] = Field(default_factory=list)
    # Some companies wrap ssh in a custom helper (corp-ssh-helper, assh,
    # teleport's tsh, etc.). ``ssh_command`` is the argv prefix used in
    # place of bare ``ssh`` -- everything else (BatchMode, key path,
    # extra args, target) is appended unchanged.
    ssh_command: list[str] = Field(default_factory=lambda: ["ssh"])
    # How a command reaches the far side.
    #
    # ``ssh host 'cmd'`` takes it as a trailing argument, and that was assumed
    # unconditionally. Some wrappers use that positional slot for something else
    # entirely: ``sf workspace ssh 'cd /x && claude …'`` answers "Workspace not
    # found: cd /x && claude …" — it wants a *workspace name* there and has no
    # remote-command form at all. Others simply ignore extra arguments and open an
    # interactive shell, which is worse, because the session then exits on EOF
    # with status 0 and empty output and every caller downstream reads that as
    # "the repo has no diff" — a silent clean review.
    #
    # ``stdin`` drives such a wrapper by piping the command into the shell it
    # opens. ``auto`` (the default) settles it by experiment once per config:
    # round-trip a sentinel through each shape and keep whichever comes back.
    # Nothing is inferred from the wrapper's name.
    command_mode: str = "auto"
    remote_workspace_dir: str = "~/.frank-remote"
    clone_url_template: str = "https://github.com/{owner}/{repo}.git"
    prepare_timeout_seconds: int = 600

    #: Settled delivery shape, filled in by the executor's first probe. Cached on
    #: the config rather than the executor because ``make_executor`` builds a fresh
    #: executor per call — without this the probe would run on every command.
    _resolved_command_mode: str | None = PrivateAttr(default=None)

    @field_validator("mode")
    @classmethod
    def mode_must_be_known(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in _KNOWN_REMOTE_MODES:
            msg = f"remote.mode must be one of {sorted(_KNOWN_REMOTE_MODES)}, got {v!r}"
            raise ValueError(msg)
        return v

    @field_validator("command_mode")
    @classmethod
    def command_mode_must_be_known(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in _KNOWN_COMMAND_MODES:
            msg = f"remote.command_mode must be one of {sorted(_KNOWN_COMMAND_MODES)}, got {v!r}"
            raise ValueError(msg)
        return v

    @field_validator("remote_workspace_dir")
    @classmethod
    def workspace_not_empty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            msg = "remote_workspace_dir must not be empty"
            raise ValueError(msg)
        return v

    @field_validator("ssh_command", mode="before")
    @classmethod
    def ssh_command_normalize(cls, v: object) -> list[str]:
        # Accept a string for ergonomics ("corp-ssh-helper --quiet") and
        # split on whitespace; lists pass through unchanged.
        if isinstance(v, str):
            parts = v.split()
        elif isinstance(v, list):
            parts = [str(p).strip() for p in v if str(p).strip()]
        else:
            msg = "ssh_command must be a string or list of strings"
            raise ValueError(msg)
        if not parts:
            msg = "ssh_command must contain at least one argument"
            raise ValueError(msg)
        return parts

    @field_validator("prepare_timeout_seconds")
    @classmethod
    def prepare_timeout_positive(cls, v: int) -> int:
        if v <= 0:
            msg = "prepare_timeout_seconds must be positive"
            raise ValueError(msg)
        return v

    @field_validator("port")
    @classmethod
    def port_in_range(cls, v: int) -> int:
        if v < 0 or v > 65535:
            msg = f"remote.port must be between 0 and 65535, got {v}"
            raise ValueError(msg)
        return v

    @model_validator(mode="after")
    def host_required_for_ssh(self) -> RemoteExecutionConfig:
        has_custom_command = self.ssh_command != ["ssh"]
        if self.mode == "ssh" and not self.host.strip() and not has_custom_command:
            msg = "remote.host is required when mode='ssh' and no custom ssh_command is set"
            raise ValueError(msg)
        return self


def _parse_cli_path(cli_path: str) -> list[str]:
    """Split a ``cli_path`` string into argv via shell quoting rules.

    Lets operators wrap a CLI in a launcher (``corp-review-runner``,
    ``uv run --with coderabbit coderabbit``, ``docker run --rm
    myorg/coderabbit``, ...) without inventing a separate field. A bare
    binary name still parses to a one-element list, so simple configs
    are unchanged.
    """
    parts = shlex.split(cli_path) if cli_path else []
    if not parts:
        msg = "cli_path must contain at least one argument"
        raise ValueError(msg)
    return parts


def _validate_cli_path(v: str) -> str:
    """Pydantic-friendly validator for ``cli_path`` fields."""
    if not v.strip():
        msg = "cli_path must not be empty"
        raise ValueError(msg)
    try:
        _parse_cli_path(v)
    except ValueError:
        raise
    return v


class CodeRabbitConfig(BaseModel):
    """Config for CodeRabbit CLI integration."""

    enabled: bool = False
    cli_path: str = "coderabbit"
    extra_args: list[str] = Field(default_factory=list)
    deduplicate: bool = True
    remote: RemoteExecutionConfig = Field(default_factory=RemoteExecutionConfig)

    @field_validator("cli_path")
    @classmethod
    def cli_path_parseable(cls, v: str) -> str:
        return _validate_cli_path(v)

    @property
    def cli_argv(self) -> list[str]:
        """``cli_path`` split into argv -- supports ``"cmd arg1 arg2"``."""
        return _parse_cli_path(self.cli_path)


class ClaudeCLIConfig(BaseModel):
    """Config for invoking the Claude CLI as a code reviewer.

    The Claude CLI does not ship a built-in PR-review subcommand, so we
    wrap it in headless prompt mode (``claude -p ...``). Our prompt asks
    Claude to emit findings in the same ``<file>:<line> - [Severity]
    <title>`` block format CodeRabbit produces, so output parsing is
    shared.
    """

    enabled: bool = False
    cli_path: str = "claude"
    # Matches the registry default; see CLAUDE_CLI_DEFAULT_MODEL.
    model: str = CLAUDE_CLI_DEFAULT_MODEL
    extra_args: list[str] = Field(default_factory=list)
    #: ``None`` takes ``CLAUDE_READONLY_ARGS`` (or what an ``agent_cli_reviewers``
    #: ``claude`` entry set explicitly); ``[]`` opts out, for a wrapper that
    #: rejects flags it does not know. The worker warns at startup either way.
    readonly_args: list[str] | None = None
    timeout_seconds: int = 300
    max_diff_chars: int = 60_000
    remote: RemoteExecutionConfig = Field(default_factory=RemoteExecutionConfig)

    @field_validator("timeout_seconds", "max_diff_chars")
    @classmethod
    def must_be_positive(cls, v: int) -> int:
        if v <= 0:
            msg = "must be positive"
            raise ValueError(msg)
        return v

    @field_validator("cli_path")
    @classmethod
    def cli_path_parseable(cls, v: str) -> str:
        return _validate_cli_path(v)

    @property
    def cli_argv(self) -> list[str]:
        """``cli_path`` split into argv -- supports ``"cmd arg1 arg2"``."""
        return _parse_cli_path(self.cli_path)


#: npm packages that install a seeded binary under another name, so an
#: ``npx`` launcher (``npx -y @anthropic-ai/claude-code``) is recognised.
_PACKAGE_BINARIES = {"claude-code": "claude", "pi-coding-agent": "pi"}


def agent_binary_in(argv: list[str], binaries: Collection[str]) -> str:
    """The first of *binaries* that *argv* runs, by basename; ``""`` if none.

    The whole argv, not just its head: ``uv run claude``, ``npx codex`` and
    ``corp-wrap claude --headless`` are the launcher shapes operator.yaml
    documents, and each still runs the binary the seed's flags are for. An npm
    package spec counts as the binary it installs, with any ``@version`` pin
    dropped: ``@anthropic-ai/claude-code@2.1.0``, ``@openai/codex@0.162.1``.
    """
    for part in argv:
        name = PurePath(part).name
        if "@" in name[1:]:
            name = name[: name.index("@", 1)]
        name = _PACKAGE_BINARIES.get(name, name)
        if name in binaries:
            return name
    return ""


class AgentCLIReviewerConfig(BaseModel):
    """Config for a general-purpose agent CLI used as a code reviewer.

    Generalizes :class:`ClaudeCLIConfig`. Any headless coding agent that
    accepts a prompt on the command line and emits free-form text can act
    as a reviewer: we feed it the shared block-format prompt and parse the
    output with the shared parser. The seeded reviewers are ``claude``,
    ``codex``, ``pi``, and ``cursor-agent``; they differ only in how a
    prompt is turned into argv.

    ``name`` is the identity and ``cli_path`` (YAML: ``command``) is the
    binary. Two entries can exec the same binary at two models; findings
    and ``agent_runs`` are keyed by name, so the second entry is a different
    reviewer rather than a second copy of the first. An entry whose name is
    not a seed still picks up that binary's unset fields (``trust_args``,
    ``--mode ask``) from the seed that owns the binary.

    * ``prompt_mode="flag"`` (claude, pi) → ``<cli> [--model M] <extra> -p <prompt>``
    * ``prompt_mode="subcommand"`` (codex) → ``<cli> exec [--model M] <extra> <prompt>``

    ``enabled`` is tri-state: ``True``/``False`` force the reviewer on/off,
    while the default ``"auto"`` means "use it iff its binary is installed"
    (resolved at worker startup — see ``worker.runner``).
    """

    model_config = ConfigDict(populate_by_name=True)

    name: str
    enabled: bool | Literal["auto"] = "auto"
    #: Binary or shell-split command (``"uv run claude"``). Defaults to
    #: ``name``. ``command`` is the same field under the name operator.yaml
    #: actually uses; without the alias it was dropped and ``cli_path`` fell
    #: back to ``name``, so a second model looked for a binary called
    #: ``cursor-agent-k3-max``.
    cli_path: str = Field(
        default="",
        validation_alias=AliasChoices("cli_path", "command"),
    )
    model: str = ""
    model_flag: str = "--model"
    prompt_mode: Literal["flag", "subcommand"] = "flag"
    prompt_arg: str = "-p"
    extra_args: list[str] = Field(default_factory=list)
    #: What the agent reviews for. ``general`` is the shared senior-reviewer
    #: prompt. ``security`` swaps in a security-only prompt and prepends the
    #: project's ``security_model`` (resolved from the project YAML with the
    #: same precedence triage uses), so the agent reports real trust-boundary
    #: crossings instead of behavior the project documents as trusted. Run it
    #: as a separate entry (e.g. a ``cursor-agent-security`` entry with
    #: ``cli_path: cursor-agent``) rather than flipping the main reviewer:
    #: findings are attributed by entry name, so one entry doing both jobs
    #: would cost the general pass.
    review_focus: Literal["general", "security"] = "general"
    #: Reviewers, by name, that take this one's turn when its CLI cannot review
    #: (missing binary, failed login, timeout, error, or usage-limit pause).
    #: They need not be enabled: a fallback-only entry is ``enabled: false``.
    fallback: list[str] = Field(default_factory=list)
    #: Flags that tell this CLI the working directory is one we meant to point it
    #: at. Separate from ``extra_args`` because it answers a different question:
    #: ``extra_args`` is how the operator wants the agent to behave, this is what
    #: the agent needs in order to run at all. Mixing them means the flag that makes
    #: verification work sits in a list people edit for taste.
    #:
    #: (Registry merging is field-by-field, verified against a real config: an entry
    #: overriding ``extra_args``, ``model``, ``enabled`` and ``remote`` still
    #: inherits the seed's ``trust_args``. So a single list would in fact have
    #: survived an override — the separation is for legibility, not to dodge a
    #: clobber.)
    #:
    #: The problem is real and measured. Every checkout this codebase drives an
    #: agent in is one it created: the review clone, and the verifier's separate
    #: ``security-verify`` tree. So the first run in each is, from the CLI's point
    #: of view, a directory nobody has vouched for. ``cursor-agent -p`` in one
    #: exits **1** with nothing on stdout and "⚠ Workspace Trust Required" on
    #: stderr, naming ``--trust``/``--yolo``/``-f`` and suggesting you "run
    #: interactively to decide" — which a worker cannot do. Verified, along with
    #: ``cursor-agent --trust -p --mode ask`` then exiting 0.
    #:
    #: ``--trust`` and not ``--yolo``: ``--yolo`` is documented as an alias for
    #: ``--force`` ("Force allow commands unless explicitly denied"), which is a
    #: different and much larger permission grant than "this directory is the one
    #: I meant". The seed keeps ``--mode ask`` doing the actual containment.
    #:
    #: Empty for ``claude``, which needs nothing: ``claude --help`` states that
    #: "the workspace trust dialog is skipped when Claude is run in non-interactive
    #: mode (via -p, or when stdout is not a TTY)". Confirmed by running it in a
    #: directory absent from ``~/.claude.json``'s project map — exit 0, and no
    #: entry added.
    trust_args: list[str] = Field(default_factory=list)
    #: Flags that keep this CLI from editing files, running shell commands or
    #: reaching the operator's MCP servers while it reads someone else's PR. A
    #: reviewer needs to read and search; anything more is what a prompt
    #: injected into the diff would use. Seeded for every built-in reviewer
    #: (``CLAUDE_READONLY_ARGS``, ``CODEX_READONLY_ARGS``,
    #: ``CURSOR_READONLY_ARGS``, ``PI_READONLY_ARGS``). The checkout's own agent
    #: config is a separate door and the agent guard
    #: (``tool_executor.guard_agent_argv``) closes it for every reviewer,
    #: seeded or not.
    #:
    #: Its own field for the reason ``trust_args`` is: registry merging is field
    #: by field, so an operator overriding ``extra_args`` keeps these. Setting
    #: ``readonly_args: []`` explicitly is the opt-out, and the worker says so at
    #: startup. The security verifier and the ``agent-cli`` LLM backend borrow a
    #: reviewer entry through ``build_invocation``, so they inherit the flags too.
    readonly_args: list[str] = Field(default_factory=list)
    #: Flags that pick the output format frank reads. Seeded for cursor-agent
    #: (``CURSOR_OUTPUT_ARGS``); ``tool_executor.final_agent_text`` reads it.
    output_args: list[str] = Field(default_factory=list)
    #: A headless agent reviewing a real diff reads files, greps, and thinks; five
    #: minutes was optimistic and the symptom was indistinguishable from a broken
    #: ssh_command, because a timeout and an unreachable host both come back as
    #: "no result". Raised to 25 minutes on the operator's measurement that a real
    #: review wants at least 5x the old budget.
    timeout_seconds: int = 1_500
    max_diff_chars: int = 60_000
    deduplicate: bool = True
    remote: RemoteExecutionConfig = Field(default_factory=RemoteExecutionConfig)

    @field_validator("timeout_seconds", "max_diff_chars")
    @classmethod
    def must_be_positive(cls, v: int) -> int:
        if v <= 0:
            msg = "must be positive"
            raise ValueError(msg)
        return v

    @model_validator(mode="after")
    def default_cli_path_to_name(self) -> AgentCLIReviewerConfig:
        """Default ``cli_path`` to ``name`` so a bare ``{name: codex}`` works."""
        if not self.cli_path.strip():
            self.cli_path = self.name
        _validate_cli_path(self.cli_path)
        return self

    @model_validator(mode="after")
    def default_claude_model(self) -> AgentCLIReviewerConfig:
        """Default the claude entry's model wherever the entry was built.

        Here, not in the seed: ``assemble_agent_cli_registry`` merges by name and
        never by field, so an operator overriding one field replaces the seed
        outright and would drop back to the CLI's default. ``model_fields_set``
        keeps an explicit ``model: ""`` meaning "pass no flag".
        """
        if self.name == "claude" and "model" not in self.model_fields_set:
            self.model = CLAUDE_CLI_DEFAULT_MODEL
        return self

    @property
    def cli_argv(self) -> list[str]:
        """``cli_path`` split into argv -- supports ``"cmd arg1 arg2"``."""
        return _parse_cli_path(self.cli_path)

    def build_invocation(self, prompt: str) -> list[str]:
        """Turn a prompt into the argv suffix appended to ``cli_argv``.

        Handles the model flag, the CLI's ``trust_args``, any operator
        ``extra_args``, and the two prompt-delivery styles. For ``subcommand``
        mode the subcommand comes first and the prompt is the trailing positional
        argument; for ``flag`` mode the prompt follows ``prompt_arg`` (e.g.
        ``-p``).

        ``trust_args`` and ``readonly_args`` go ahead of ``extra_args`` so an
        operator's own flags win a conflict, and after the subcommand in
        ``subcommand`` mode — a flag before ``exec`` is a flag to the wrong parser.
        """
        model_part = [self.model_flag, self.model] if self.model else []
        # A config written before readonly_args existed restates the read-only
        # flags in extra_args (``extra_args: ["--mode", "ask"]``); pass them once.
        readonly = (
            [] if _contains_run(self.extra_args, self.readonly_args) else list(self.readonly_args)
        )
        # An operator who picks their own format (--output-format) gets it, alone.
        output = self.output_args
        if output and output[0] in self.extra_args:
            output = []
        fixed = [*self.trust_args, *readonly, *output, *self.extra_args]
        if self.prompt_mode == "subcommand":
            return [self.prompt_arg, *model_part, *fixed, prompt]
        return [*model_part, *fixed, self.prompt_arg, prompt]


#: ``claude`` with exactly Read, Grep and Glob, no MCP servers, and no settings
#: from the checkout it runs in.
#:
#: An allowlist (``--tools``), not a denylist: with claude 2.1.299, Magpie's
#: ``--disallowedTools Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch,Task``
#: still left 34 tools in the session's init event, among them ``Monitor``
#: (runs shell commands under the operator's own ``Bash(...)`` allow rules),
#: ``Workflow`` and ``SendMessage``; ``--tools Read,Grep,Glob`` left those three
#: and nothing else. A denylist also misses every tool Claude Code adds later.
#:
#: ``--setting-sources user``: the reviewer runs in a checkout of the PR and
#: ``-p`` skips the workspace-trust prompt, so without it claude loads the PR's
#: own ``.claude/settings.json``, whose hooks are shell commands run outside
#: the tool system. Verified: a SessionStart hook in the checkout ran without
#: this flag and did not run with it. ``--strict-mcp-config`` with no
#: ``--mcp-config`` loads no MCP servers. ``--tools`` takes a variadic list,
#: which ends at the next ``-``-flag, so it goes last. The approach started
#: from Apache Magpie's adapter (``tools/adversarial-review/src/
#: adversarial_review/backends.py`` at apache/magpie commit
#: dadb315caa8b881fc1d2195bef03223dac25915a); both changes are worth sending
#: back.
CLAUDE_READONLY_ARGS: tuple[str, ...] = (
    "--setting-sources",
    "user",
    "--strict-mcp-config",
    "--tools",
    "Read,Grep,Glob",
)

#: ``cursor-agent``'s read-only Q&A mode. ``-p`` on its own is documented as
#: having "access to all tools, including write and shell". It was in the seed's
#: ``extra_args``, where an operator's ``extra_args`` override replaced it.
CURSOR_READONLY_ARGS: tuple[str, ...] = ("--mode", "ask")

#: cursor-agent's text output glues assistant messages together ("START"+"DONE." prints
#: "STARTDONE."); the event stream keeps them apart for ``final_agent_text``.
CURSOR_OUTPUT_ARGS: tuple[str, ...] = ("--output-format", "stream-json")

#: ``codex exec`` in its read-only sandbox, without the operator's
#: ``$CODEX_HOME/config.toml``. The config file is where codex's MCP servers
#: live, and an empty-table override does not remove them: codex deep-merges
#: ``-c mcp_servers={}`` into the user layer and every server stays enabled.
#: Verified with codex-cli 0.162.1 and a throwaway CODEX_HOME holding one fake
#: server: ``-c mcp_servers={}`` spawned it, ``--ignore-user-config`` did not.
#: (Apache Magpie's adapter, which these flags started from, uses the empty
#: override; the finding is worth sending upstream.) Auth still comes from
#: CODEX_HOME. The cost is that a model provider or profile set in
#: config.toml is not loaded either; frank's ``model`` field still passes
#: ``--model``, and an operator who needs their config.toml can set
#: ``readonly_args: ["-s", "read-only"]`` and accept the MCP exposure.
#: Project hooks need persisted trust in codex, which frank never grants.
CODEX_READONLY_ARGS: tuple[str, ...] = ("-s", "read-only", "--ignore-user-config")

#: ``pi`` with its four read-only tools. Its default set is read, bash, edit and
#: write, and the seed used to pass nothing, so a reviewer pointed at a
#: stranger's PR had a shell. ``--tools`` is an allowlist that also filters
#: tools an extension registers (``agent-session.js`` ``isAllowedTool`` in
#: pi-coding-agent 0.73.1). Not ``--no-extensions``: the operator's own
#: extensions may be what supplies their model provider, and the checkout's
#: ``.pi/`` (extensions *and* packages, which ``--no-extensions`` would not
#: stop) is kept away by the agent guard instead.
#:
#: ``--no-context-files``: pi reads ``AGENTS.md``/``CLAUDE.md`` from the working
#: directory *and every parent* into its system prompt. The checkout's copy is
#: the PR author's text (a prompt the guard doesn't move, since it is a tracked
#: file the review may need to read as code), and a clone under frank's own data
#: directory also picked up frank's 40K-token CLAUDE.md — measured 2026-12-01, a
#: one-line question on LunaRoute ran past five minutes with it and answered in
#: seconds without. The agent can still ``read`` either file as a file.
PI_READONLY_ARGS: tuple[str, ...] = ("--tools", "read,grep,find,ls", "--no-context-files")

#: Cortex Code (``cortex exec``, "coco") with exactly Read, Grep and Glob, no MCP
#: servers and no saved history. ``--allowed`` is variadic and swallows the
#: positional prompt, so the boolean flags go after it to end the list. Verified
#: with Cortex Code v0.26.1029: a write attempt was refused.
COCO_READONLY_ARGS: tuple[str, ...] = ("--allowed", "Read,Grep,Glob", "--no-history", "--no-mcp")


def _default_agent_cli_reviewers() -> list[AgentCLIReviewerConfig]:
    """Seed the registry with the auto-detected agent reviewers.

    Each is named after its binary and defaults to ``enabled="auto"``, so it runs
    only when that binary is present on PATH (local mode). Operators can override any entry by name
    in ``operator.yaml`` or add their own agents to the list.
    """
    return [
        # model comes from default_claude_model, not from here.
        AgentCLIReviewerConfig(
            name="claude",
            cli_path="claude",
            prompt_mode="flag",
            prompt_arg="-p",
            readonly_args=list(CLAUDE_READONLY_ARGS),
        ),
        # ``codex exec`` accepts ``-m, --model <MODEL>`` (verified via
        # ``codex exec --help``), so the default ``model_flag="--model"`` works
        # for codex; no override needed.
        AgentCLIReviewerConfig(
            name="codex",
            cli_path="codex",
            prompt_mode="subcommand",
            prompt_arg="exec",
            readonly_args=list(CODEX_READONLY_ARGS),
        ),
        AgentCLIReviewerConfig(
            name="pi",
            cli_path="pi",
            prompt_mode="flag",
            prompt_arg="-p",
            readonly_args=list(PI_READONLY_ARGS),
        ),
        # Cursor's headless agent. The binary is ``cursor-agent``, not ``cursor``.
        #
        # ``--mode ask`` is not a preference, it is the safety property: ``-p`` on
        # its own is documented as having "access to all tools, including write and
        # shell", and this is a reviewer pointed at a checkout of someone else's
        # PR. ``ask`` is the read-only Q&A mode, which is all a reviewer needs.
        #
        # The argv shape works out the same as claude's even though the two differ:
        # for claude ``-p`` carries the prompt, for cursor-agent ``-p``/``--print``
        # is a boolean and the prompt is positional. Either way the suffix is
        # ``[-p, <prompt>]``. Verified against ``cursor-agent --help`` and by
        # invoking it (it parsed the arguments and stopped at authentication).
        # Named after the binary, like every other seed, because ``cli_path``
        # defaults to ``name``: a config entry of ``- name: cursor`` would
        # otherwise look for a binary called ``cursor`` (the editor) and quietly
        # never run.
        #
        # ``--trust`` is not optional here, it is what makes the thing run at all.
        # Every directory this codebase points an agent at is one it created — the
        # review clone, the verifier's separate ``security-verify`` tree — so the
        # first invocation in each is in a workspace cursor-agent has never been
        # told to trust, and it refuses: exit 1, empty stdout, "⚠ Workspace Trust
        # Required" on stderr, advising you to "run 'agent' interactively to
        # decide". A worker has no interactive anything. Its own field rather than
        # ``extra_args`` because it is what makes the agent run at all, not a
        # preference — and because an operator editing ``--mode`` should not have to
        # know it's carrying this around.
        AgentCLIReviewerConfig(
            name="cursor-agent",
            prompt_mode="flag",
            prompt_arg="-p",
            trust_args=["--trust"],
            readonly_args=list(CURSOR_READONLY_ARGS),
            output_args=list(CURSOR_OUTPUT_ARGS),
        ),
        # Cortex Code ("coco"). Off, not auto: it is a paid reviewer on every PR, and
        # the reason to name it is usually as somebody's ``fallback`` or a
        # mergeability triager. ``- name: coco`` needs ``command: cortex``.
        AgentCLIReviewerConfig(
            name="cortex",
            enabled=False,
            prompt_mode="subcommand",
            prompt_arg="exec",
            readonly_args=list(COCO_READONLY_ARGS),
        ),
    ]


def _contains_run(haystack: list[str], needle: list[str]) -> bool:
    """Whether *needle* appears in *haystack* as a contiguous run."""
    if not needle:
        return False
    n = len(needle)
    return any(haystack[i : i + n] == needle for i in range(len(haystack) - n + 1))


def _fill_unset_reviewer_fields(
    supplied: AgentCLIReviewerConfig, seed: AgentCLIReviewerConfig
) -> None:
    """Copy seed fields the operator did not write.

    ``model_fields_set`` is the line: an explicit ``model: ""`` or
    ``extra_args: []`` stays. ``name`` and ``cli_path`` are the identity and
    the binary, so a second model on the same command keeps both. Lists and
    nested models are copied so two entries do not share a mutable
    ``extra_args``.
    """
    for field_name in type(seed).model_fields:
        if field_name in ("name", "cli_path") or field_name in supplied.model_fields_set:
            continue
        value = getattr(seed, field_name)
        if isinstance(value, BaseModel):
            value = value.model_copy(deep=True)
        elif isinstance(value, list):
            value = list(value)
        setattr(supplied, field_name, value)


class SnowflakeReviewConfig(BaseModel):
    """Config for the Snowflake code review CLI integration.

    Mirrors the CodeRabbit shape: invokes ``snowflake-code-review review
    --base-commit <sha> --prompt-only`` and parses the same finding block
    format.
    """

    enabled: bool = False
    cli_path: str = "snowflake-code-review"
    extra_args: list[str] = Field(default_factory=list)
    deduplicate: bool = True
    remote: RemoteExecutionConfig = Field(default_factory=RemoteExecutionConfig)

    @field_validator("cli_path")
    @classmethod
    def cli_path_parseable(cls, v: str) -> str:
        return _validate_cli_path(v)

    @property
    def cli_argv(self) -> list[str]:
        """``cli_path`` split into argv -- supports ``"cmd arg1 arg2"``."""
        return _parse_cli_path(self.cli_path)


class JiraConfig(BaseModel):
    """Config for JIRA integration (v1.5)."""

    enabled: bool = False
    server: str = ""
    project_prefix: str = ""
    # Identities (display names or usernames) that should increase PR scoring
    # when they created or commented on the linked ticket.
    priority_authors: list[str] = Field(default_factory=list)

    @field_validator("server")
    @classmethod
    def server_must_be_url(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        if v and not v.startswith(("http://", "https://")):
            msg = "JIRA server must be a URL starting with http:// or https://"
            raise ValueError(msg)
        return v

    @field_validator("priority_authors")
    @classmethod
    def priority_authors_normalized(cls, v: list[str]) -> list[str]:
        return [name.strip() for name in v if name.strip()]


KNOWN_COMMUNITY_SOURCE_TYPES: frozenset[str] = frozenset(
    {"mailing-list", "discourse", "discord", "perplexity", "github-issues", "sentry"}
)


class CommunitySourceConfig(BaseModel):
    """Config for a single community context source (v1.5)."""

    type: str
    name: str = ""
    archive_url: str = ""
    base_url: str = ""
    timeout_seconds: int = 30
    guild_id: str = ""  # Discord-specific
    bot_token_env: str = ""  # Discord-specific
    cache_ttl_days: int = 7
    niceness_delay_seconds: float = 2.0  # delay between requests

    # IMAP fields for private/authenticated mailing lists (e.g. Apache private@).
    # When imap_host is set and type is "mailing-list", the IMAP fetcher is used
    # instead of the public lists.apache.org API.
    imap_host: str = ""
    imap_port: int = 993
    imap_user: str = ""
    imap_pass: str = ""  # use ${ENV_VAR} syntax; expanded at YAML load time by config/loader.py
    imap_folder: str = "INBOX"
    use_ssl: bool = True

    @field_validator("type")
    @classmethod
    def type_must_be_known(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in KNOWN_COMMUNITY_SOURCE_TYPES:
            logger.warning(
                "Unknown community source type '%s'; known: %s",
                v,
                ", ".join(sorted(KNOWN_COMMUNITY_SOURCE_TYPES)),
            )
        return v

    @field_validator("timeout_seconds")
    @classmethod
    def timeout_must_be_positive(cls, v: int) -> int:
        if v <= 0:
            msg = "timeout_seconds must be positive"
            raise ValueError(msg)
        return v


class DownstreamConfig(BaseModel):
    """Config for cross-project downstream detection (v1.5)."""

    project: str
    repo: str
    tracked_apis_file: str = ""


class PostingConfig(BaseModel):
    """Config for comment posting mode (v1.5)."""

    mode: str = "draft-only"  # draft-only | confidence-gated
    confidence_threshold: float = 0.85
    bot_token_env: str = "GITHUB_TOKEN_BOT"

    @field_validator("mode")
    @classmethod
    def mode_must_be_valid(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in ("draft-only", "confidence-gated"):
            msg = "posting mode must be 'draft-only' or 'confidence-gated'"
            raise ValueError(msg)
        return v

    @field_validator("confidence_threshold")
    @classmethod
    def threshold_in_range(cls, v: float) -> float:
        if not 0.0 <= v <= 1.0:
            msg = "confidence_threshold must be between 0.0 and 1.0"
            raise ValueError(msg)
        return v


class SentryConfig(BaseModel):
    """Config for Sentry integration (v1.5)."""

    enabled: bool = False
    auth_token_env: str = "SENTRY_AUTH_TOKEN"
    org_slug: str = ""
    project_slug: str = ""
    score_weight: int = 15


class PerplexityConfig(BaseModel):
    """Config for Perplexity API integration (v1.5)."""

    enabled: bool = False
    api_key_env: str = "PERPLEXITY_API_KEY"
    mode: str = "both"  # general | technical | both

    @field_validator("mode")
    @classmethod
    def mode_must_be_valid(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in ("general", "technical", "both"):
            msg = "Perplexity mode must be 'general', 'technical', or 'both'"
            raise ValueError(msg)
        return v


KNOWN_API_MISUSE_REGISTRIES: frozenset[str] = frozenset({"pypi", "maven"})


class APIMisuseConfig(BaseModel):
    """Config for the api-misuse review check.

    Looks up upstream docs for functions called in the diff and asks the LLM
    to flag misuse (complexity-on-large-input, deprecated APIs, ignored
    return values, etc.). Disabled by default; opt in via
    ``llm_checks: ["api-misuse"]`` in the project YAML.
    """

    enabled: bool = False
    registries: list[str] = Field(default_factory=lambda: ["pypi", "maven"])
    cache_ttl_days: int = 7
    max_calls_per_pr: int = 30
    fetch_timeout_seconds: float = 10.0
    # When True, also fetch hosted docs (readthedocs/javadoc.io). When False,
    # use only registry metadata + docstrings (faster, no scraping).
    scrape_hosted_docs: bool = True

    @field_validator("registries")
    @classmethod
    def registries_must_be_known(cls, v: list[str]) -> list[str]:
        normalized = [r.strip().lower() for r in v if r.strip()]
        for r in normalized:
            if r not in KNOWN_API_MISUSE_REGISTRIES:
                logger.warning(
                    "Unknown api-misuse registry '%s'; known: %s",
                    r,
                    ", ".join(sorted(KNOWN_API_MISUSE_REGISTRIES)),
                )
        return normalized

    @field_validator("cache_ttl_days")
    @classmethod
    def cache_ttl_non_negative(cls, v: int) -> int:
        if v < 0:
            msg = "cache_ttl_days must be non-negative"
            raise ValueError(msg)
        return v

    @field_validator("max_calls_per_pr")
    @classmethod
    def max_calls_positive(cls, v: int) -> int:
        if v <= 0:
            msg = "max_calls_per_pr must be positive"
            raise ValueError(msg)
        return v

    @field_validator("fetch_timeout_seconds")
    @classmethod
    def timeout_positive(cls, v: float) -> float:
        if v <= 0:
            msg = "fetch_timeout_seconds must be positive"
            raise ValueError(msg)
        return v


class BackportConfig(BaseModel):
    """Config for the backport review check.

    When a PR declares itself a backport / cherry-pick of another PR or commit,
    the check fetches the source diff and flags differences from the backport's
    diff. Enable via ``llm_checks: ["backport"]``. The check is deterministic
    (non-LLM).

    ``ignore_paths`` are ``fnmatch`` globs of paths where divergence between the
    source and the backport is expected and should be suppressed (changelogs,
    version bumps, lockfiles, etc.). A trailing slash (or a bare directory
    name) matches everything under that directory: ``"docs/"`` and ``"docs"``
    both ignore ``docs/anything.md``. Plain globs like ``"*.lock"`` or
    ``"CHANGELOG*"`` also work.
    """

    enabled: bool = True
    warn_on_missing_hunks: bool = True
    warn_on_extra_files: bool = True
    warn_on_altered_hunks: bool = True
    ignore_paths: list[str] = Field(default_factory=list)
    # Hard cap on the size (in characters) of the EXTERNALLY-FETCHED SOURCE diff
    # only — the original PR/commit diff this check pulls from the forge. It does
    # NOT cap the PR's own backport diff (the runner already bounds that). A
    # source larger than this short-circuits to a single informational finding
    # instead of being parsed (OOM guard).
    max_source_diff_chars: int = 1_000_000
    # Reserved flag for a future LLM semantic-drift layer. Currently a no-op:
    # setting it True does nothing yet (the deterministic comparison is the
    # only path). Kept so config written against it validates.
    llm_semantic_drift: bool = False

    @field_validator("max_source_diff_chars")
    @classmethod
    def max_source_diff_chars_positive(cls, v: int) -> int:
        if v <= 0:
            msg = "max_source_diff_chars must be positive"
            raise ValueError(msg)
        return v


KNOWN_LLM_PROVIDERS: frozenset[str] = frozenset(
    {
        "stub",
        "claude",
        "claude-code",
        "openai",
        "gemini",
        "ollama",
        "llama-cpp",
        "vllm",
        "rlm",
        # Not an API at all: shells out to a coding-agent CLI (possibly over SSH)
        # and reads stdout. See review/backends/agent_cli_backend.py.
        "agent-cli",
    }
)

# Transports for the "claude-code" provider (see LLMBackendConfig.transport).
KNOWN_LLM_TRANSPORTS: frozenset[str] = frozenset({"cli", "acp"})

# Combine strategies for the optional RLM rejection judge (v1.5).
KNOWN_RLM_COMBINE_MODES: frozenset[str] = frozenset({"max", "average", "rlm-only"})

# RLM execution backends: deterministic in-process map-reduce, or the
# authentic "model writes code" notebook running in a sandboxed container.
KNOWN_RLM_EXECUTION_MODES: frozenset[str] = frozenset({"map-reduce", "notebook"})


class LLMBackendConfig(BaseModel):
    """Config for which LLM backend to use for review generation."""

    provider: str = "stub"
    model: str = ""
    api_key_env: str = ""
    base_url: str = ""
    temperature: float = 0.3
    max_tokens: int = 4096
    #: Extra request fields for OpenAI-compatible gateways (passed as the
    #: SDK's ``extra_body``). For a thinking-mode model served behind such a
    #: gateway, ``chat_template_kwargs: {enable_thinking: false}`` stops the
    #: reasoning from consuming the whole output budget and returning an empty
    #: completion — observed on qwen3.8 at llm.apache.org, where prompts over
    #: ~100K chars reliably came back empty with thinking on.
    extra_body: dict[str, object] = Field(default_factory=dict)
    #: How many requests this process may have in flight to this gateway (same
    #: ``base_url`` + ``api_key_env``) at once; 0 is unlimited. Shared across every
    #: tier on the gateway, since tiers inherit both. llm.apache.org enforces
    #: ``max_parallel_requests: 4`` per key and answers the fifth with a 429 —
    #: with concurrent reviews and concurrent checks that is the normal case, so
    #: the worker waits for a slot instead of spending a retry on it. Defaults
    #: to that same 4: every reviewer runner and every check thread shares
    #: these slots, and a gateway past its limit answers with a penalty wait
    #: rather than more throughput.
    max_parallel_requests: int = 4
    #: Tokens (prompt + completion) this process may send this gateway per
    #: rolling minute; 0 is unlimited. Same sharing as max_parallel_requests.
    #: llm.apache.org's LiteLLM enforces a per-key TPM (500000, reported in
    #: ``x-litellm-key-tpm-limit``) and counts prompt tokens even when its
    #: prefix cache serves them; a burst over it is answered 429 with a 60s
    #: Retry-After, which parks every thread that hit it for a full minute. A
    #: check pass is ~25 calls over the same 20-40K-token PR, so without pacing
    #: the second half of every large PR waited out that penalty.
    max_tokens_per_minute: int = 0
    # Only consulted when ``provider == "claude-code"``: talks to a local
    # Claude Code agent instead of calling the Anthropic API, so no API key
    # is needed (billed via the agent's own logged-in auth). ``transport``
    # picks how: "cli" (default) shells out to ``cli_path`` in headless
    # prompt mode (``claude -p ... --output-format json``); "acp" speaks
    # the Agent Client Protocol (JSON-RPC over stdio,
    # https://agentclientprotocol.com/) to ``acp_command`` -- empty defaults
    # to ``npx @zed-industries/claude-code-acp``. ``cli_timeout_seconds``
    # bounds a single call under either transport.
    transport: str = "cli"
    cli_path: str = "claude"
    acp_command: str = ""
    cli_timeout_seconds: int = 300
    #: Only consulted when ``provider == "agent-cli"``: names an entry in
    #: ``agent_cli_reviewers`` to borrow the CLI path, argv shape, ``trust_args``,
    #: ``extra_args`` and — the point of it for a remote setup — the whole ``remote``
    #: block from. Same borrowing as ``security_triage.verifier.reviewer``, for the
    #: same reason: one description of how to reach the box the agent runs on.
    #:
    #: ``model`` on this entry overrides the borrowed one, so a single
    #: ``agent_cli_reviewers`` entry can serve PR review, verification and this
    #: backend at three different models.
    reviewer: str = ""
    # Recursive Language Model settings (v1.5). Only consulted when
    # ``provider == "rlm"``; ignored (with a warning) for other providers.
    rlm: RLMConfig | None = None

    @field_validator("provider")
    @classmethod
    def provider_must_be_known(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in KNOWN_LLM_PROVIDERS:
            logger.warning(
                "Unknown LLM provider '%s'; known values: %s",
                v,
                ", ".join(sorted(KNOWN_LLM_PROVIDERS)),
            )
        return v

    @field_validator("transport")
    @classmethod
    def transport_must_be_known(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in KNOWN_LLM_TRANSPORTS:
            logger.warning(
                "Unknown claude-code transport '%s'; known values: %s",
                v,
                ", ".join(sorted(KNOWN_LLM_TRANSPORTS)),
            )
        return v

    @model_validator(mode="after")
    def agent_cli_needs_a_reviewer(self) -> LLMBackendConfig:
        """``provider: agent-cli`` without ``reviewer`` cannot do anything.

        A warning rather than an error, matching how this class treats an unknown
        provider — a config that boots and complains beats one that refuses, since
        this file also carries the credentials everything else needs. But it is said
        at load time and names the field, rather than surfacing later as a backend
        that returns nothing.

        The reverse (``reviewer`` set on a non-agent-cli provider) is also worth a
        word: it silently does nothing, and the likely cause is someone expecting it
        to redirect an ``openai`` entry at a CLI.
        """
        if self.provider == "agent-cli" and not self.reviewer.strip():
            logger.warning(
                "An llm_backends entry has provider: agent-cli but no `reviewer`. It "
                "must name an agent_cli_reviewers entry to borrow the CLI and remote "
                "config from, e.g. `reviewer: cursor-agent`. This backend will not run."
            )
        elif self.reviewer.strip() and self.provider != "agent-cli":
            logger.warning(
                "An llm_backends entry sets `reviewer: %s` with provider: %s. `reviewer` "
                "is only read for provider: agent-cli, so it is being ignored here.",
                self.reviewer,
                self.provider,
            )
        return self

    @field_validator("temperature")
    @classmethod
    def temperature_in_range(cls, v: float) -> float:
        if not 0.0 <= v <= 2.0:
            msg = "temperature must be between 0.0 and 2.0"
            raise ValueError(msg)
        return v

    @field_validator("max_tokens")
    @classmethod
    def max_tokens_positive(cls, v: int) -> int:
        if v <= 0:
            msg = "max_tokens must be positive"
            raise ValueError(msg)
        return v

    @model_validator(mode="after")
    def warn_rlm_misplaced(self) -> LLMBackendConfig:
        if self.rlm is not None and self.provider != "rlm":
            logger.warning(
                "'rlm' settings provided on a '%s' backend; they are only used when "
                "provider == 'rlm' and will be ignored here.",
                self.provider,
            )
        return self


def _positive(v: int, name: str) -> int:
    if v <= 0:
        msg = f"{name} must be positive"
        raise ValueError(msg)
    return v


class RLMConfig(BaseModel):
    """Recursive Language Model orchestration settings (v1.5, opt-in).

    The RLM decomposes a large PR (per file, then per hunk) and dispatches
    focused "leaf" reviews to an ordinary backend (``leaf``), then aggregates
    the findings. Recursion is bounded entirely by these knobs — cost never
    runs away. When the whole PR fits under ``leaf_token_budget`` the engine
    skips decomposition and behaves like a single normal backend call.
    """

    leaf: LLMBackendConfig = Field(default_factory=LLMBackendConfig)
    max_depth: int = 2
    max_sub_calls: int = 30
    leaf_token_budget: int = 8000
    total_token_budget: int = 200_000
    concurrency: int = 4
    # When True, spend one extra leaf call synthesizing an overall vibe;
    # otherwise the vibe is assembled deterministically from leaf vibes.
    synthesis_call: bool = False

    # Execution backend. "map-reduce" (default) runs the deterministic
    # in-process decomposition. "notebook" runs the authentic RLM: the model
    # writes Python in a Jupyter notebook executed inside a sandboxed
    # container, with the PR bound to a `CONTEXT` variable and helpers to
    # recurse into any model and search the code. Notebook mode is worker-only
    # (needs Docker); it degrades to map-reduce when Docker/Jupyter are absent.
    execution: str = "map-reduce"
    # Container image for notebook mode. Must have nbclient + ipykernel
    # available (e.g. a prebuilt jupyter image). Run with --network=none.
    image: str = "python:3.12-slim"
    container_timeout: int = 300
    # Budget on brokered model calls per notebook session (cost guard).
    max_model_calls: int = 40

    @field_validator("max_depth")
    @classmethod
    def depth_in_range(cls, v: int) -> int:
        if v < 1:
            msg = "max_depth must be >= 1"
            raise ValueError(msg)
        return v

    @field_validator(
        "max_sub_calls",
        "leaf_token_budget",
        "total_token_budget",
        "concurrency",
        "container_timeout",
        "max_model_calls",
    )
    @classmethod
    def caps_positive(cls, v: int) -> int:
        return _positive(v, "RLM budget value")

    @field_validator("execution")
    @classmethod
    def execution_must_be_known(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in KNOWN_RLM_EXECUTION_MODES:
            msg = f"execution must be one of: {', '.join(sorted(KNOWN_RLM_EXECUTION_MODES))}"
            raise ValueError(msg)
        return v


class RLMScoringConfig(BaseModel):
    """Optional RLM-based scoring/rejection judges (v1.5, opt-in, default off).

    These are *additive* — they never replace the sklearn rejection predictor.
    ``interest_enabled`` lets the RLM produce the ``llm_interest`` scoring
    signal; ``rejection_judge_enabled`` lets it contribute a P(rejection)
    estimate that is combined with the sklearn value per ``rejection_combine``.
    """

    interest_enabled: bool = False
    rejection_judge_enabled: bool = False
    rejection_combine: str = "max"
    leaf: LLMBackendConfig = Field(default_factory=LLMBackendConfig)
    max_sub_calls: int = 20
    leaf_token_budget: int = 8000
    total_token_budget: int = 120_000

    @field_validator("rejection_combine")
    @classmethod
    def combine_must_be_known(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in KNOWN_RLM_COMBINE_MODES:
            msg = f"rejection_combine must be one of: {', '.join(sorted(KNOWN_RLM_COMBINE_MODES))}"
            raise ValueError(msg)
        return v

    @field_validator("max_sub_calls", "leaf_token_budget", "total_token_budget")
    @classmethod
    def caps_positive(cls, v: int) -> int:
        return _positive(v, "RLM scoring budget value")


# LLMBackendConfig references RLMConfig (forward ref) which references
# LLMBackendConfig — resolve the cycle now that both are defined.
LLMBackendConfig.model_rebuild()


KNOWN_SCHEDULE_FREQUENCIES: frozenset[str] = frozenset({"daily", "weekly", "monthly"})

KNOWN_QUANTIZATION_MODES: frozenset[str] = frozenset({"qlora-4bit", "qlora-8bit", "lora"})

KNOWN_FT_PROVIDERS: frozenset[str] = frozenset(
    {"ollama", "vllm", "llama-cpp", "modal", "runpod", "together"}
)

KNOWN_FT_SLOTS: frozenset[str] = frozenset({"first-pass", "fast", "primary", "reasoning"})

KNOWN_MERGE_METHODS: frozenset[str] = frozenset({"merge", "squash", "rebase"})


class AutoScheduleConfig(BaseModel):
    """Config for automatic fine-tuning scheduling (v2)."""

    enabled: bool = False
    check_frequency: str = "weekly"
    min_new_actions: int = 50
    notify_on_completion: bool = True

    @field_validator("check_frequency")
    @classmethod
    def frequency_must_be_known(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in KNOWN_SCHEDULE_FREQUENCIES:
            msg = f"check_frequency must be one of: {', '.join(sorted(KNOWN_SCHEDULE_FREQUENCIES))}"
            raise ValueError(msg)
        return v

    @field_validator("min_new_actions")
    @classmethod
    def min_actions_positive(cls, v: int) -> int:
        if v <= 0:
            msg = "min_new_actions must be positive"
            raise ValueError(msg)
        return v


class DatasetRefreshConfig(BaseModel):
    """Config for incremental training data refresh (v2)."""

    enabled: bool = True
    frequency: str = "daily"

    @field_validator("frequency")
    @classmethod
    def frequency_must_be_known(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in KNOWN_SCHEDULE_FREQUENCIES:
            msg = f"frequency must be one of: {', '.join(sorted(KNOWN_SCHEDULE_FREQUENCIES))}"
            raise ValueError(msg)
        return v


class FineTuningConfig(BaseModel):
    """Config for fine-tuning pipeline (v2 — Tier 3 learning)."""

    enabled: bool = False
    default_base_model: str = "Qwen/Qwen2.5-Coder-7B-Instruct"
    quantization: str = "qlora-4bit"
    target_hardware: str = "3090"
    auto_schedule: AutoScheduleConfig = Field(default_factory=AutoScheduleConfig)
    dataset_refresh: DatasetRefreshConfig = Field(default_factory=DatasetRefreshConfig)

    @field_validator("quantization")
    @classmethod
    def quantization_must_be_known(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in KNOWN_QUANTIZATION_MODES:
            logger.warning(
                "Unknown quantization mode '%s'; known: %s",
                v,
                ", ".join(sorted(KNOWN_QUANTIZATION_MODES)),
            )
        return v


class FineTunedModelConfig(BaseModel):
    """Config for a deployed fine-tuned model on a project (v2)."""

    enabled: bool = False
    provider: str = "ollama"
    model: str = ""
    endpoint: str = "http://localhost:11434"
    slot: str = "first-pass"
    refine_with: str = "primary"

    @field_validator("provider")
    @classmethod
    def provider_must_be_known(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in KNOWN_FT_PROVIDERS:
            logger.warning(
                "Unknown fine-tuned model provider '%s'; known: %s",
                v,
                ", ".join(sorted(KNOWN_FT_PROVIDERS)),
            )
        return v

    @field_validator("slot")
    @classmethod
    def slot_must_be_known(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in KNOWN_FT_SLOTS:
            msg = f"slot must be one of: {', '.join(sorted(KNOWN_FT_SLOTS))}"
            raise ValueError(msg)
        return v


class MergeQueueConfig(BaseModel):
    """Config for merge queue tracking and execution (v2)."""

    enabled: bool = False
    required_approvals: int = 1
    require_ci_pass: bool = True
    require_no_conflicts: bool = True
    merge_script: str = ""
    auto_merge: bool = False
    merge_method: str = "merge"
    model_config = ConfigDict(populate_by_name=True)

    post_merge_restack_enabled: bool = False
    restack_enabled: bool = Field(default=False, alias="restack")
    restack_target_branch: str = "main"
    migration_globs: list[str] = Field(default_factory=lambda: ["*/migrations/*.py"])
    delete_stale_migrations: bool = True
    ci_wait_timeout_seconds: int = 900
    ci_poll_interval_seconds: int = 30
    push_force_with_lease: bool = True
    stale_migration_strategy: str = "app-local-diff"
    restack_commit_scope: str = "merge-queue"
    # Command used to regenerate migrations during a restack. This runs the
    # *target repo's* project code, so operators should point it at a
    # sandboxed invocation (e.g. ["docker", "run", "--rm", "-v", ...,
    # "img", "python", "manage.py", "makemigrations"]) rather than executing
    # it on the worker host. Kept behind the off-by-default restack flags.
    restack_makemigrations_cmd: list[str] = Field(
        default_factory=lambda: ["python", "manage.py", "makemigrations"]
    )

    @field_validator("required_approvals")
    @classmethod
    def approvals_non_negative(cls, v: int) -> int:
        if v < 0:
            msg = "required_approvals must be non-negative"
            raise ValueError(msg)
        return v

    @field_validator("merge_method")
    @classmethod
    def merge_method_must_be_known(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in KNOWN_MERGE_METHODS:
            msg = f"merge_method must be one of: {', '.join(sorted(KNOWN_MERGE_METHODS))}"
            raise ValueError(msg)
        return v

    @field_validator("restack_target_branch")
    @classmethod
    def restack_target_branch_not_empty(cls, v: str) -> str:
        normalized = v.strip()
        if not normalized:
            msg = "restack_target_branch must not be empty"
            raise ValueError(msg)
        return normalized

    @field_validator("migration_globs")
    @classmethod
    def migration_globs_not_empty(cls, v: list[str]) -> list[str]:
        normalized = [glob.strip() for glob in v if glob.strip()]
        if not normalized:
            msg = "migration_globs must contain at least one non-empty glob pattern"
            raise ValueError(msg)
        return normalized

    @field_validator("ci_wait_timeout_seconds")
    @classmethod
    def ci_wait_timeout_in_bounds(cls, v: int) -> int:
        if v < 60 or v > 7200:
            msg = "ci_wait_timeout_seconds must be between 60 and 7200"
            raise ValueError(msg)
        return v

    @field_validator("ci_poll_interval_seconds")
    @classmethod
    def ci_poll_interval_in_bounds(cls, v: int) -> int:
        if v < 5 or v > 300:
            msg = "ci_poll_interval_seconds must be between 5 and 300"
            raise ValueError(msg)
        return v

    @model_validator(mode="after")
    def normalize_restack_flags(self) -> MergeQueueConfig:
        if self.post_merge_restack_enabled:
            self.restack_enabled = True
        if not self.restack_enabled:
            self.delete_stale_migrations = False
        if self.ci_poll_interval_seconds >= self.ci_wait_timeout_seconds:
            msg = "ci_poll_interval_seconds must be lower than ci_wait_timeout_seconds"
            raise ValueError(msg)
        return self


# Check names (lowercased, fnmatch) that do not flake: a lint, type-check or
# compile step that fails is a real failure until the operator says otherwise.
DEFAULT_DETERMINISTIC_CHECKS: tuple[str, ...] = (
    "*lint*",
    "*format*",
    "*mypy*",
    "*type*check*",
    "*compile*",
    "*scalastyle*",
    "*checkstyle*",
    "*license*",
    "*ruff*",
    "*black*",
)

DEFAULT_REBASE_REQUEST_TEMPLATE = (
    "Hi @{author}, thanks for the PR! CI failed on {checks}, which looks like it "
    "may be a flaky or unrelated failure rather than something in this change. "
    "Could you rebase onto the latest `{base_branch}` (or push an empty commit) to "
    "re-trigger CI? If it comes back green I'm happy to take another look."
)


class MergeReadinessConfig(BaseModel):
    """Config for the "Almost Ready to Merge" queue.

    Which open PRs probably deserve an LGTM or a merge from the operator, so
    they can go in and merge the happy ones. On by default: it costs three read
    calls per refreshed PR (reviews, check runs, commit statuses) and does
    nothing else until a button is pressed. The learning half — dismissal
    reasons, flake confirmations — needs no flag either; it only has data once
    the operator has said something. Scoring lives in
    ``scoring/merge_readiness.py``.
    """

    enabled: bool = True
    # Readiness score (0-1) at or above which a PR is listed as almost ready.
    ready_threshold: float = 0.5
    # Glob patterns (case-insensitive, matched against the check name) the
    # project already knows to be flaky. A failure on one of these is "probably
    # a flake" from day one; every other check has to earn it through the
    # learned history (a rebase that went green, or the operator saying so).
    flaky_checks: list[str] = Field(default_factory=list)
    # A failing check whose name matches one of these is assumed real — lint,
    # type and compile steps don't flake. Learned history can still override.
    deterministic_checks: list[str] = Field(
        default_factory=lambda: list(DEFAULT_DETERMINISTIC_CHECKS)
    )
    # Bigger than this (additions + deletions) is never "almost ready": it
    # needs a real review session, not a one-click LGTM.
    max_diff_lines: int = 2000
    # Older than this (days since the upstream update) is stale, not ready.
    # 0 disables the staleness blocker.
    stale_after_days: int = 90
    # Unknown CI (no checks reported for the head) counts as not ready when
    # True. Set False for forges or repos with no CI at all.
    require_ci: bool = True
    # CI-failure analysis (scoring/ci_analysis.py). Layer 1 — comparing a PR's
    # failing checks against the base branch's current CI — is deterministic and
    # cheap, so it runs for readiness candidates whenever enabled. Layer 2 reads
    # each still-unexplained failure with an LLM (flake / real-caused-by-PR /
    # pre-existing); it is opt-in because it spends a call per failing check.
    ci_analysis: bool = True
    ci_analysis_llm: bool = False
    # Require an approval from someone in ``committers`` before a PR is listed.
    require_committer_approval: bool = False
    # Body of the approving review the LGTM button posts.
    lgtm_body: str = "LGTM"
    # The comment the "Ask to rebase" button posts on a PR whose CI failure
    # looks like a flake. ``{author}``, ``{checks}`` and ``{base_branch}`` are
    # filled in.
    rebase_request_template: str = DEFAULT_REBASE_REQUEST_TEMPLATE

    @field_validator("ready_threshold")
    @classmethod
    def ready_threshold_in_range(cls, v: float) -> float:
        if not 0.0 <= v <= 1.0:
            msg = "merge_readiness.ready_threshold must be between 0.0 and 1.0"
            raise ValueError(msg)
        return v

    @field_validator("max_diff_lines")
    @classmethod
    def max_diff_lines_positive(cls, v: int) -> int:
        if v <= 0:
            msg = "merge_readiness.max_diff_lines must be positive"
            raise ValueError(msg)
        return v

    @field_validator("stale_after_days")
    @classmethod
    def stale_after_days_non_negative(cls, v: int) -> int:
        if v < 0:
            msg = "merge_readiness.stale_after_days must be >= 0 (0 disables)"
            raise ValueError(msg)
        return v

    @field_validator("rebase_request_template")
    @classmethod
    def rebase_request_template_not_empty(cls, v: str) -> str:
        if not v.strip():
            msg = "merge_readiness.rebase_request_template must not be empty"
            raise ValueError(msg)
        return v


#: What kind of thing broke. The keys a rule or the model may answer with; the
#: dashboard chip and the comment heading come from the label.
CI_FAILURE_CATEGORIES: dict[str, str] = {
    "ci-setup": "CI did not run (fork setup)",
    "merge-conflict": "Branch conflicts with the base branch",
    "lint": "Style / lint check",
    "license": "License header check",
    "dependency-manifest": "Dependency manifest out of date",
    "binary-compat": "Binary compatibility check",
    "protobuf": "Protobuf / generated code check",
    "compile": "Build / compile error",
    "test": "Test failure",
    "golden-file": "Generated or golden file out of date",
    "docs": "Documentation build",
    "infra": "CI infrastructure problem",
    "base-broken": "Already failing on the base branch",
    "unknown": "Unclassified failure",
}

#: Whose problem it is, which is what decides what the comment asks for:
#: ``pr`` — the author changes the PR; ``setup`` — the author fixes their fork or
#: branch; ``flake`` — a re-run, no code change; ``pre-existing`` — not theirs,
#: wait for the base branch; ``unknown`` — frank could not tell.
CI_FAILURE_CAUSES: tuple[str, ...] = ("pr", "setup", "flake", "pre-existing", "unknown")

DEFAULT_CI_FAILURE_INTRO = (
    "Hi @{author}, thanks for the PR! CI is failing on the latest commit (`{sha}`). "
    "Here is what I can see from the logs:"
)
DEFAULT_CI_FAILURE_OUTRO = (
    "Pushing to the PR branch re-runs CI. If any of this looks wrong, or you get "
    "stuck, say so here and I'll take another look."
)


class CIFailureRuleConfig(BaseModel):
    """One project-specific "when this fails, tell the author that" rule.

    The built-in table knows Apache Spark's jobs; this is how any other project
    (or a Spark quirk the table missed) gets the same treatment without a model
    call. ``job`` and ``step`` are case-insensitive globs against the failed
    job (or check) name and its failed step (``a|b`` matches either); ``log``
    is a regex searched in the check's title, summary and log excerpt. Every
    field given must match.
    Project rules are tried before the built-in ones.
    """

    name: str = ""
    job: str = ""
    step: str = ""
    log: str = ""
    category: str = "unknown"
    cause: str = "pr"
    # One sentence saying what failed, and what the author should do about it.
    # Both go into the drafted comment as written.
    summary: str = ""
    remediation: str = ""

    @model_validator(mode="after")
    def _valid_rule(self) -> CIFailureRuleConfig:
        if not (self.job or self.step or self.log):
            msg = "ci_failure.rules: a rule needs at least one of job, step or log"
            raise ValueError(msg)
        if self.category not in CI_FAILURE_CATEGORIES:
            msg = (
                f"ci_failure.rules: unknown category {self.category!r}; "
                f"one of {', '.join(CI_FAILURE_CATEGORIES)}"
            )
            raise ValueError(msg)
        if self.cause not in CI_FAILURE_CAUSES:
            msg = (
                f"ci_failure.rules: unknown cause {self.cause!r}; "
                f"one of {', '.join(CI_FAILURE_CAUSES)}"
            )
            raise ValueError(msg)
        if self.log:
            try:
                re.compile(self.log)
            except re.error as exc:
                msg = f"ci_failure.rules: log pattern {self.log!r} is not a valid regex: {exc}"
                raise ValueError(msg) from exc
        if not self.remediation.strip():
            msg = "ci_failure.rules: a rule needs a remediation (what to tell the author)"
            raise ValueError(msg)
        return self


class CIFailureConfig(BaseModel):
    """Classify a PR's CI failure and draft the fix for its author.

    ``review/ci_failure.py``, the "CI Failures" dashboard tab. For an open PR
    whose CI is red on its current head: read which job and step failed and
    what the log said, decide what kind of failure it is and whose problem,
    and draft one conversation comment telling the author what to do. Nothing
    is posted until the operator presses the button.

    Separate from ``merge_readiness`` on purpose. That queue's CI reading asks
    "is this red run a flake, so the PR is mergeable anyway" and only for PRs
    somebody already approved. This asks "what should the author do" for a PR
    nobody may have looked at yet, so it does not wait on, or need, a green
    run or an approval.

    ``enabled`` gates the *automatic* pass only: each cycle, find the failing
    PRs and classify up to ``max_per_run`` of them. On by default since
    2026-12: the queue is only useful if every red PR is already read when
    the operator opens the tab, the rule layer (most Spark failures) costs
    forge reads and no model call, and nothing is ever posted without a
    button press. Set it false to spend nothing until a button is pressed; the
    per-PR "Classify CI failure" button and the tab's "Find failing PRs"
    button work either way.
    """

    enabled: bool = True
    # Which built-in rule table applies. ``auto`` uses the Apache Spark table
    # for a repository named ``spark`` and the generic one otherwise.
    profile: str = "auto"
    # Ask a model about failures no rule explains (a test failure: is it this
    # PR, or a flake?). Rule-explained failures never spend a call. False
    # leaves those failures listed as unclassified in the draft.
    use_llm: bool = True
    # PRs classified per project per run (a cycle's pass, or one button press).
    # The rest stay listed as unclassified and are taken most recently updated
    # first next time.
    max_per_run: int = 25
    # Only PRs updated upstream within this many days. A PR that has been red
    # since spring does not need a comment today. 0 disables the cut-off.
    active_within_days: int = 14
    include_drafts: bool = False
    # Leave the project's committers (the config's list plus committer_repos)
    # out of the automatic pass. Off by default: a committer's red PR is as
    # worth a one-line "this is the flaky suite, re-run" as anyone's, and the
    # comment is never posted without a button press.
    skip_committers: bool = False
    # Authors to leave out of the automatic pass (bots, mostly). Exact logins.
    skip_authors: list[str] = Field(default_factory=list)
    rules: list[CIFailureRuleConfig] = Field(default_factory=list)
    # Delete the posted comment again once it no longer applies: the PR's head
    # moved past the commit it was about, or CI passed on that commit.
    # Only ever the comment frank posted (its stored id), only on an open PR.
    # review/comment_cleanup.py.
    retract_stale_comment: bool = True
    # The comment's opening and closing lines. ``{author}``, ``{sha}`` (short)
    # and ``{base_branch}`` are filled in. The per-failure sections between
    # them come from the rules and the model.
    comment_intro: str = DEFAULT_CI_FAILURE_INTRO
    comment_outro: str = DEFAULT_CI_FAILURE_OUTRO

    @field_validator("profile")
    @classmethod
    def profile_known(cls, v: str) -> str:
        if v not in ("auto", "spark", "generic"):
            msg = "ci_failure.profile must be one of: auto, spark, generic"
            raise ValueError(msg)
        return v

    @field_validator("max_per_run")
    @classmethod
    def max_per_run_positive(cls, v: int) -> int:
        if v <= 0:
            msg = "ci_failure.max_per_run must be positive"
            raise ValueError(msg)
        return v

    @field_validator("active_within_days")
    @classmethod
    def active_within_days_non_negative(cls, v: int) -> int:
        if v < 0:
            msg = "ci_failure.active_within_days must be >= 0 (0 disables)"
            raise ValueError(msg)
        return v


class DevelocityConfig(BaseModel):
    """Test history from a Develocity server, as flake evidence.

    ``data_access/develocity``. Develocity (https://develocity.apache.org for
    ASF projects) keeps the outcome of every test class in every build that
    published a build scan. A project whose own CI publishes them has, there,
    the one thing a PR's log cannot say: how the failed suite has been doing
    on the base branch without this change. The CI Failures queue reads it for
    a failed test the PR did not touch, and the Branch CI dig shows it to the
    model.

    One source among several, and an incomplete one: only builds that
    published a scan are there (for Spark, the sbt jobs of apache/spark's own
    runs on master — no PySpark, no fork PR builds, no release line older than
    the one that started publishing), so "not listed" never means "does not
    flake". Off unless a project turns it
    on, because it only works where the project publishes scans.
    """

    enabled: bool = False
    server: str = "https://develocity.apache.org"
    # The root project name builds are published under. Empty: the repo name.
    project: str = ""
    # Environment variable holding a Develocity access key. With one, the
    # documented API (/api/tests/containers) is asked first; without, or when
    # it refuses, the same JSON the server's public Tests dashboard reads.
    access_key_env: str = "DEVELOCITY_ACCESS_KEY"
    # How far back to count, in days.
    window_days: int = 14
    # The build tag that names the branch a build ran on; ``{branch}`` is the
    # PR's base branch. Spark tags its scans with the branch name.
    branch_tag: str = "{branch}"
    # Tags every counted build must also carry (``CI`` keeps local builds out).
    tags: list[str] = Field(default_factory=lambda: ["CI"])
    # A suite must have failed (or been retried, Develocity's "flaky") in at
    # least this many base-branch builds in the window to count as evidence.
    min_failures: int = 1
    # One read per project and branch is kept this long.
    cache_minutes: int = 30

    @field_validator("server")
    @classmethod
    def server_is_https_url(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        if v and not v.startswith(("https://", "http://")):
            msg = "develocity.server must be a URL (https://develocity.example.org)"
            raise ValueError(msg)
        return v

    @model_validator(mode="after")
    def numbers_positive(self) -> DevelocityConfig:
        if self.window_days <= 0 or self.min_failures <= 0 or self.cache_minutes < 0:
            msg = "develocity: window_days and min_failures must be positive, cache_minutes >= 0"
            raise ValueError(msg)
        if self.enabled and not self.server:
            msg = "develocity.enabled needs develocity.server"
            raise ValueError(msg)
        return self


DEFAULT_FORK_SETUP_INTRO = (
    "Hi @{author}, thanks for the PR! CI has not run on the latest commit (`{sha}`) yet, "
    "and it looks like the fix is a settings change rather than a code change:"
)
DEFAULT_FORK_SETUP_OUTRO = (
    "If something here doesn't match what you see, say so and I'll take another look."
)


class ForkSetupConfig(BaseModel):
    """Find PRs whose CI never ran because of how the fork is set up.

    ``review/fork_setup.py``, the "Fork Setup" dashboard tab. Two kinds of
    PR land there: one whose head carries an ``action_required`` check (on
    Apache Spark, the ``Build`` check's "PR build setup requires attention"
    guidance: Actions off on the fork, a PR from the fork's ``master``, a
    branch too old to have the build workflow), and one whose workflow runs
    on the upstream repository are waiting for a maintainer to approve them.
    The first gets a drafted comment for the author naming the exact setting;
    the second gets an "Approve workflows" button. Both are buttons.

    ``enabled`` gates only the automatic detection pass, and defaults on: it
    is a handful of forge reads per new candidate and one listing per project
    per cycle, no model, and nothing it finds reaches GitHub without a press.
    """

    enabled: bool = True
    # Candidate PRs diagnosed per project per run (a cycle's pass, or a press).
    max_per_run: int = 20
    # The fork-side workflow that builds a PR, as a repo path. Empty means the
    # profile's default: ``.github/workflows/build_main.yml`` for Apache Spark
    # (``ci_failure.profile``), none otherwise — without one, the diagnosis
    # quotes the check's own guidance rather than reading the fork.
    build_workflow: str = ""
    # The comment's opening and closing lines; ``{author}``, ``{sha}`` (short)
    # and ``{base_branch}`` are filled in.
    comment_intro: str = DEFAULT_FORK_SETUP_INTRO
    comment_outro: str = DEFAULT_FORK_SETUP_OUTRO
    # Delete the posted comment again once it no longer applies: the PR's head
    # moved past the commit it was about, or no check on that commit needs
    # setup any more (the fork's build is running or has run).
    # Only ever the comment frank posted (its stored id), only on an open PR.
    # review/comment_cleanup.py.
    retract_stale_comment: bool = True

    @field_validator("max_per_run")
    @classmethod
    def max_per_run_positive(cls, v: int) -> int:
        if v <= 0:
            msg = "fork_setup.max_per_run must be positive"
            raise ValueError(msg)
        return v


#: Whose problem a broken branch build is. ``commit`` — a commit that landed
#: since the last green run broke it (``culprit`` names it when one can be
#: told apart); ``flake`` — nothing that landed explains it (a flaky test, the
#: CI infrastructure, a moving dependency); ``unknown`` — frank could not tell.
BRANCH_CI_CAUSES: tuple[str, ...] = ("commit", "flake", "unknown")


class BisectCommandConfig(BaseModel):
    """One project rule for what to run when a job fails: ``branch_ci.bisect.commands``.

    ``job`` / ``step`` are case-insensitive globs (``a|b`` for either) over the
    failed job's name and the step it died at, as in ``ci_failure.rules``.
    ``command`` runs in the checkout, in the test runner's container. These
    placeholders are filled from the job's log, and a rule whose placeholder
    comes out empty is passed over:

    * ``{suites}``: the failing JVM suites, fully qualified where the log says so.
    * ``{suite_names}``: the same suites, class names only.
    * ``{python_tests}``: the failing Python test modules.
    * ``{tests}``: whatever the log named, cases included.
    * ``{pytest_nodes}``: pytest node ids from its ``FAILED`` lines.

    ``fail_pattern`` is a regex the output must match for a non-zero exit to
    count as "this commit fails". Without one, any non-zero exit counts.
    Anything else (a build that did not finish, a timeout) is "can't tell
    here", the way ``git bisect skip`` is. ``needs_build`` runs
    ``tests.build_command`` first. Spark's PySpark tests need the jars, but a
    ``build/sbt testOnly`` builds what it needs itself.
    """

    job: str = ""
    step: str = ""
    command: str
    fail_pattern: str = ""
    needs_build: bool = False

    @field_validator("fail_pattern")
    @classmethod
    def fail_pattern_compiles(cls, v: str) -> str:
        if v:
            try:
                re.compile(v)
            except re.error as exc:
                msg = f"branch_ci.bisect.commands fail_pattern {v!r} is not a valid regex: {exc}"
                raise ValueError(msg) from exc
        return v


class BranchCIBisectConfig(BaseModel):
    """Find the commit that broke a branch by re-running only the part that failed.

    ``review/branch_bisect.py``. After the dig, an incident with a commit range
    and a failure that is not a flake is bisected in the test runner's
    container (``tests:``: image, offline build cache, ``--network=none``).
    Each failure gets the narrowest command that re-runs it: the failed suite
    (``build/sbt "sql/testOnly *JoinSuite"``), the failed PySpark module
    (``python/run-tests --testnames ...``), the module that stopped compiling,
    the lint step that failed, or a project rule's command. Never the whole
    build.

    The search is ordered to spend as few runs as possible. It reproduces at
    the first red commit first: a pass there means the failure did not
    reproduce, and the search stops. Then it tries the dig's suspect and that
    commit's parent: two runs, when the dig was right. Then it binary-searches
    what is left. A commit that cannot be built or run is skipped, not blamed.
    The last green commit is re-run only when the answer depends on it.

    It needs ``tests.enabled`` and Docker. Those are the opt-in, so this is on
    by default; without them the incident page says what to set. The commits
    run are ones already on the project's branch, so they are trusted the way
    a PR's base is: the build-cache warm gets network, the runs never do.
    Nothing is posted anywhere. A confirmed culprit goes on the incident and
    into an alert.
    """

    enabled: bool = True
    #: Container runs per bisect, across every failure it bisects. A 100-commit
    #: range needs about 8. Spark's narrowed runs are 20-60 minutes each.
    max_runs: int = 10
    #: Failures bisected per incident, one target each, most likely cause first.
    max_targets: int = 2
    #: Commits searched at most. A longer range is cut to the newest ones, and
    #: the result says so.
    max_range: int = 300
    #: Runs before every narrowed command, after the build cache is copied in.
    #: For Spark it is where the sbt launcher the warm stashed in $HOME goes
    #: back into build/: ``cp $HOME/sbt-launch-*.jar build/``.
    setup_command: str = ""
    #: How Spark's built-in targets start sbt, profiles included. ``hive``,
    #: ``hive-thriftserver`` and friends are only sbt projects under their profiles.
    sbt_command: str = "build/sbt -Phive -Phive-thriftserver"
    #: Project rules, tried before the built-in ones.
    commands: list[BisectCommandConfig] = Field(default_factory=list)
    #: Raise a "bisected" alert (emailed in alert mode) when a bisect finishes
    #: with an answer.
    notify: bool = True

    @field_validator("max_runs", "max_targets", "max_range")
    @classmethod
    def positive(cls, v: int) -> int:
        if v <= 0:
            msg = "branch_ci.bisect: max_runs, max_targets and max_range must be positive"
            raise ValueError(msg)
        return v


class BranchCIConfig(BaseModel):
    """Watch CI on the project's own branches and dig into a breakage.

    ``review/branch_ci.py``, the "Branch CI" dashboard tab. Every
    ``interval_minutes`` the worker lists the completed workflow runs on the
    default branch and the release lines and groups them into *series* — one
    workflow, on one branch, for one event. A series whose latest verdict
    turns red opens an incident; the incident is dug into straight away (the
    failed jobs and their logs, the commits that landed since the series was
    last green, the project's rules, the job's flake history, then one model
    call naming the likeliest culprit) and raised as an alert, which emails
    the operator when alert mode is on. A green run closes it, and says so.

    Scheduled builds count: Apache Spark's per-branch builds
    (``build_branch35.yml`` and friends) run on ``master`` and name the branch
    they test in the workflow's name, which is how a red "Build (branch-3.5,
    ...)" is blamed on branch-3.5's commits rather than master's.

    On by default: a sweep is one branch listing and one runs listing per
    watched branch, a commits read per new incident, and one model call per
    new incident. Nothing is posted anywhere; the alert is the output.
    GitHub Actions only — another forge is skipped with one line saying so.
    """

    enabled: bool = True
    #: Branches to watch, exactly. Empty means discover them: the default
    #: branch, plus every branch matching ``branch_patterns`` that has had a
    #: commit within ``active_within_days``, newest first, at most
    #: ``max_branches`` of those.
    branches: list[str] = Field(default_factory=list)
    branch_patterns: list[str] = Field(
        default_factory=lambda: [r"^branch-\d", r"^release[-/]", r"^v?\d+\.\d+$", r"^stable[-/]"]
    )
    active_within_days: int = 180
    max_branches: int = 12
    #: Run events that count. ``push`` is a commit landing; ``schedule`` the
    #: nightlies. ``pull_request`` runs are never read.
    events: list[str] = Field(default_factory=lambda: ["push", "schedule"])
    #: Workflow name or path globs (case-insensitive) to leave out, e.g. a
    #: publish job that is red whenever a mirror is down.
    ignore_workflows: list[str] = Field(default_factory=list)
    #: How often the worker sweeps this project.
    interval_minutes: int = 30
    #: Completed runs read per branch per sweep (one page; at most 100).
    runs_per_branch: int = 100
    #: Ask a model to name the culprit and the cause. The rule, history and
    #: file-overlap layers run either way.
    use_llm: bool = True
    #: Consecutive red runs of a series before it alerts. 1 alerts on the first
    #: one; 2 waits for a second red run, which is how to stop a one-off flake
    #: emailing you (the incident is on the dashboard from the first).
    min_failed_runs: int = 1
    #: Raise a "back to green" alert when an incident closes.
    notify_recovery: bool = True
    #: Commits read (with their changed files) per incident.
    max_suspects: int = 25
    #: Find the culprit by re-running only the failed part on the range.
    bisect: BranchCIBisectConfig = Field(default_factory=BranchCIBisectConfig)

    @field_validator("branch_patterns")
    @classmethod
    def branch_patterns_compile(cls, v: list[str]) -> list[str]:
        for pattern in v:
            try:
                re.compile(pattern)
            except re.error as exc:
                msg = f"branch_ci.branch_patterns entry {pattern!r} is not a valid regex: {exc}"
                raise ValueError(msg) from exc
        return v

    @field_validator("interval_minutes", "runs_per_branch", "min_failed_runs", "max_suspects")
    @classmethod
    def positive(cls, v: int) -> int:
        if v <= 0:
            msg = "branch_ci: interval_minutes, runs_per_branch, min_failed_runs and max_suspects "
            msg += "must be positive"
            raise ValueError(msg)
        return v

    @field_validator("active_within_days", "max_branches")
    @classmethod
    def non_negative(cls, v: int) -> int:
        if v < 0:
            msg = "branch_ci: active_within_days and max_branches must be >= 0 (0 disables)"
            raise ValueError(msg)
        return v


class SupportedAgentConfig(BaseModel):
    """Config for a supported AI agent type in direct feedback."""

    name: str = ""
    session_pattern: str = ""
    feedback_method: str = "url-open"  # "url-open" or "api"
    api_endpoint_env: str = ""


class AgentFeedbackConfig(BaseModel):
    """Config for direct agent feedback channel (v1.25)."""

    direct_session_enabled: bool = True
    supported_agents: list[SupportedAgentConfig] = Field(default_factory=list)


class AlertsConfig(BaseModel):
    """Operator-level config for alert mode.

    Alert mode watches for two things: PRs raised by others that overlap
    work the operator has in flight, and security reports sitting in the
    queue or in triage. Alerts are always recorded in the database; email
    delivery additionally requires a recipient (``email`` here, falling
    back to ``digest_email``) and SMTP settings. Missing email config
    degrades gracefully — alerts are recorded but nothing is sent.
    """

    enabled: bool = False
    # Recipient for alert emails. Empty falls back to digest_email; if
    # both are empty, alerts are recorded but no email is sent.
    email: str = ""
    # Alert on security reports in the queue (status "new") or in triage
    # (status "triaging"). Also covers reports not tied to any project.
    security_reports: bool = True
    # Alert when CI goes red (and back to green) on a project's own branches
    # — master and the release lines (review/branch_ci.py, ``branch_ci:`` in
    # the project YAML). The branch-CI sweep sends its alert at once rather
    # than waiting for the end of the poll cycle.
    branch_ci: bool = True


class ProjectAlertsConfig(BaseModel):
    """Per-project config for alert mode.

    Only consulted when the operator-level ``alerts.enabled`` master
    switch is on. ``working_paths``/``working_keywords`` declare what the
    operator is actively working on; PRs by others touching the same
    files as the operator's own open PRs always count as overlap.
    """

    enabled: bool = True
    # Alert when someone else's PR overlaps the operator's in-flight work.
    working_overlap: bool = True
    # Alert on security reports attached to this project.
    security_reports: bool = True
    # Alert when CI breaks (or recovers) on this project's branches.
    branch_ci: bool = True
    # Path patterns (glob or prefix, like watched_paths) describing code
    # the operator is actively working on.
    working_paths: list[str] = Field(default_factory=list)
    # Keywords matched against PR title/body (case-insensitive).
    working_keywords: list[str] = Field(default_factory=list)


class EmailConfig(BaseModel):
    """Config for email digest delivery.

    Secret fields (``smtp_pass``) should use ``${ENV_VAR}`` syntax in
    YAML so the actual secret is never stored in config files.
    """

    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_pass: str = ""  # typically "${REVIEW_AGENT_SMTP_PASS}"
    from_address: str = "frank@localhost"
    use_tls: bool = True

    @field_validator("smtp_port")
    @classmethod
    def port_must_be_positive(cls, v: int) -> int:
        if v <= 0:
            msg = "smtp_port must be positive"
            raise ValueError(msg)
        return v


class SecurityEmailConfig(BaseModel):
    """Config for security report email inbox (IMAP).

    Secret fields should use ``${ENV_VAR}`` syntax.
    """

    enabled: bool = False
    imap_host: str = ""
    imap_port: int = 993
    imap_user: str = ""
    imap_pass: str = ""  # typically "${SECURITY_EMAIL_PASS}"
    use_ssl: bool = True
    folder: str = "INBOX"
    poll_interval_seconds: int = 300
    timeout_seconds: int = 30
    # Optional tag applied to messages ingested as security reports, so the
    # mailbox itself shows what frank has picked up. Applied as a Gmail label
    # (X-GM-LABELS) when the server supports it, else a standard IMAP keyword.
    # Empty (the default) keeps the inbox path fully read-only.
    ingested_tag: str = ""  # e.g. "frank/ingested"

    @field_validator("imap_port")
    @classmethod
    def port_must_be_positive(cls, v: int) -> int:
        if v <= 0:
            msg = "imap_port must be positive"
            raise ValueError(msg)
        return v

    @field_validator("ingested_tag")
    @classmethod
    def ingested_tag_must_be_imap_safe(cls, v: str) -> str:
        v = v.strip()
        # Printable ASCII only, and nothing that would break IMAP quoting.
        # (Spaces are fine — Gmail labels allow them; the keyword fallback
        # sanitizes them.)
        if any(ch in v for ch in ('"', "\\")) or not all(" " <= ch <= "~" for ch in v):
            msg = "ingested_tag must be printable ASCII without quotes or backslashes"
            raise ValueError(msg)
        return v

    @field_validator("poll_interval_seconds")
    @classmethod
    def poll_interval_must_be_positive(cls, v: int) -> int:
        if v <= 0:
            msg = "poll_interval_seconds must be positive"
            raise ValueError(msg)
        return v


class SecurityVerifierConfig(BaseModel):
    """Config for the deep verifier: does this reported vulnerability exist?

    Triage reads the *report* and rules on plausibility from the text plus a CVE
    lookup. This reads the *code*: it puts a coding agent in a checkout of the
    project with the report in hand and asks it to go and look. Slow and
    expensive — one long agent run per branch — so it never fires without either
    a button press or an explicit opt-in at import.

    That last sentence is why ``enabled`` now defaults True. It used to default
    False, which made two gates in series for one action: the operator had to set
    a flag *and* press the button, and the flag was the invisible one. What
    actually happened is what you'd expect — an import with the "verify against
    the code" box ticked queued nothing, logged its reason to a worker log nobody
    was tailing, and looked like a bug in the checkbox. The button and the
    ``--verify`` flag are the consent; they are explicit, they are per-report, and
    they cannot be reached by accident. A second flag in front of them protected
    nothing that they don't already protect.

    Set it False if you want the button gone in an install where somebody else
    might press it — that is the case it is still good for.

    ``reviewer`` names an entry in ``agent_cli_reviewers`` and borrows its CLI
    path, argv shape and — the point of this, for a remote setup — its
    ``remote`` block. There is no second copy of "how do I reach the box where
    the agent runs".

    ``extra_args`` is where the depth knobs go. Deliberately not a hardcoded
    ``--ultra``: the flag for "think as hard as you can" differs per CLI and
    changes between releases, so the operator names it and it stays correct
    without a code change.

    The branch list is the reason this is per-project rather than per-file: a
    vulnerability that is real on ``master`` may be absent from ``branch-3.5``
    because the code was rewritten, or real on both and only fixed on one. A
    verdict without a branch attached isn't actionable.
    """

    enabled: bool = True
    #: Which ``agent_cli_reviewers`` entry to borrow the CLI and remote config from.
    reviewer: str = "claude"
    #: Override the reviewer's model. Empty means "whatever the reviewer uses".
    model: str = ""
    #: Appended to the agent's argv. Where "run it in ultra mode" is expressed.
    extra_args: list[str] = Field(default_factory=list)
    #: Per-branch budget. A real investigation reads files and runs greps; the
    #: review-path default of 300s is nowhere near enough.
    timeout_seconds: int = 1800
    #: Branches beyond the default one, newest-committed first. Each costs a full
    #: agent run, so the cap is the cost control.
    max_branches: int = 3
    #: A branch with no commits in this long is not a branch anyone is shipping
    #: from, and verifying against it is spend with no consumer.
    branch_active_within_days: int = 180
    #: Regexes for "a named version branch". The defaults cover Spark's
    #: ``branch-4.0``/``branch-3.5``, plus the common ``release-*`` and ``v1.2``
    #: shapes. Anchored at the start; matched against the short branch name.
    branch_patterns: list[str] = Field(
        default_factory=lambda: [r"^branch-\d", r"^release[-/]", r"^v?\d+\.\d+$", r"^stable[-/]"]
    )

    @field_validator("branch_patterns")
    @classmethod
    def patterns_must_compile(cls, v: list[str]) -> list[str]:
        """Reject an unparseable regex here, where the operator can see it.

        Otherwise one typo escaped as a bare ``re.error`` out of
        ``select_branches`` — a function documented "never raises" — killing the
        WorkerCommand with a message about character sets and none of the
        name-the-setting diagnostics every other gate in that module produces.
        """
        for pattern in v:
            try:
                re.compile(pattern)
            except re.error as exc:
                msg = f"branch_patterns entry {pattern!r} is not a valid regex: {exc}"
                raise ValueError(msg) from exc
        return v

    #: How much of the report to hand the agent. A scanner archive's raw entry can
    #: be enormous and the prompt has to leave room for the agent to work.
    max_report_chars: int = 12_000

    #: Extra instructions for the verifying agent, from the operator.
    #:
    #: ``extra_args`` reaches the CLI's argv, not the prompt, so there was no way to
    #: tell the agent anything project-specific — "don't trust stale build output",
    #: "the shaded jars under assembly/ are generated", "check the Python bindings
    #: too". Those are exactly the things one maintainer knows and the prompt can't.
    #:
    #: Appended **after** the report block, and that ordering is the security
    #: property rather than a formatting choice. Before it, operator text would sit
    #: inside the region the prompt frames as untrusted, so the agent is being told
    #: to disregard its instructions; worse, it would separate the "UNTRUSTED DATA"
    #: framing from the data it describes, which is the sentence stopping a report
    #: from steering an agent that has tool access.
    prompt_addendum: str = ""

    #: Whether each verification run gets a genuinely fresh tree.
    #:
    #: Off by default because on a Spark-sized repo it is not free, and the warm
    #: tree is what most operators want. What it buys when on: ``git clean -xdff``
    #: rather than the ordinary ``-ffd``, so ignored files go too — an accumulated
    #: ``target/`` from a previous run, generated sources, anything a prior agent
    #: wrote. That matters here more than it looks, because the agent's whole job is
    #: to judge what is present on this branch, and a stale generated file is a file
    #: it will read and believe.
    #:
    #: Not the same question as freshness of *history*, which is unconditional: see
    #: ``verifier.refresh_from_upstream``, which fetches every branch and tag on
    #: every run whatever this is set to.
    fresh_worktree: bool = False
    #: Refuse to verify a report whose text trips the prompt-injection patterns,
    #: rather than running it and saying so.
    #:
    #: Off by default, because blocking assumes an intake this tool doesn't have.
    #: On an ASF project a report reaches the operator through security@, gets
    #: read by the security team, and gets read again by the maintainer before it
    #: is pasted in — three humans ahead of the agent. Against that, a hard
    #: refusal buys little and costs a specific, likely case: a report *about* a
    #: prompt-injection vulnerability quotes the payload it is reporting, so the
    #: detector fires on precisely the reports an ML project most needs to
    #: verify, and the feature refuses the ones that matter.
    #:
    #: Turn it on if reports reach the verifier without a human in between — an
    #: unattended email ingest, or a bulk import of somebody else's scanner
    #: output. The patterns are still scanned and still reported either way; this
    #: only decides whether a hit stops the run.
    refuse_on_injection: bool = False

    #: Where the verification checkout lives, under the remote workspace dir. Kept
    #: separate from the review pipeline's clone on purpose: this one gets checked
    #: out onto arbitrary release branches and left there, and doing that to the
    #: tree the review path is mid-diff on would corrupt an unrelated review.
    workspace_subdir: str = "security-verify"


class ExploitVerifyConfig(BaseModel):
    """Config for the exploit verifier: does the reported exploit actually fire?

    A sibling of the deep verifier that answers a different question. The deep
    verifier reads the code and says whether the vulnerability is *there*. This
    puts a coding agent in the checkout and asks it to actually *reproduce* the
    exploit — set up the preconditions the report describes, run the proof of
    concept, and observe whether the vulnerability fires. One agent run on the
    default branch, not per-branch: "is this exploitable in the code as it
    stands" is a single question, and the per-branch version of it is the deep
    verifier's job.

    Sibling of the sandbox too. The sandbox runs ``parsed_poc`` verbatim as a
    shell script in a network-less container — cheap, dumb, and exactly what the
    reporter wrote. This hands the whole report to an agent that can read the
    code, build the preconditions the report only *describes*, and decide
    whether the exploit is reachable. Use both: the sandbox is the cheap
    first cut, this is the expensive second opinion.

    Borrows ``verifier.reviewer`` for the CLI and remote config — one
    description of how to reach the box the agent runs on, not two. ``model``
    overrides the reviewer's model; empty means "use the verifier's", so a
    stronger model for exploitation doesn't force a stronger model for the
    read-only verifier.

    ``enabled`` defaults True for the same reason ``verifier.enabled`` does:
    nothing here runs until a button press or an explicit opt-in at import, and
    a second flag in front of those protected nothing they don't already protect.
    """

    enabled: bool = True
    #: Override the reviewer's model. Empty means "use the verifier's model".
    model: str = ""
    #: Appended to the agent's argv, like ``verifier.extra_args``.
    extra_args: list[str] = Field(default_factory=list)
    #: One agent run, one branch, so the budget is the same as a single verifier
    #: branch. A real attempt to reproduce can run the code, so leave room.
    timeout_seconds: int = 1800
    #: How much of the report to hand the agent. Same default as the verifier.
    max_report_chars: int = 12_000
    #: Extra instructions for the exploit-verifying agent, from the operator.
    #: Appended after the report block, same ordering rule as the verifier's.
    prompt_addendum: str = ""
    #: Where the exploit checkout lives. A sibling of the verifier's, so a pool
    #: thread running both widens each to its own worktree (``lane_subdir``).
    workspace_subdir: str = "security-exploit"
    #: Whether to ``git clean -xdff`` (remove ignored files too) before each run.
    #: Defaults True — unlike the read-only verifier, this agent *runs code*, so
    #: a stale ``.so`` or generated source left by a prior branch/report can swing
    #: a reproduced/not-reproduced verdict. The verifier defaults False because it
    #: reads source and gigabytes of build output per branch switch is not free on a
    #: Spark-sized tree; here the agent builds and runs, so a clean tree is the
    #: cheaper mistake to make.
    fresh_worktree: bool = True


class PatchEvalConfig(BaseModel):
    """Config for the patch evaluator: is this proposed patch a good change?

    A third sibling of the deep verifier and the exploit verifier, answering a
    different question again. The deep verifier says whether the vulnerability is
    *there*; the exploit verifier says whether the exploit *fires*; this says
    whether the proposed patch is a good change *setting aside whether it fixes a
    security hole* — because a report ruled "not a security issue" can still
    carry a patch worth landing as an ordinary improvement, and the security path
    (private ticket, no PR) doesn't apply to that.

    Read-only: this agent reviews the patch against the surrounding code, it does
    not run anything. So ``fresh_worktree`` defaults False (the read-only
    verifier's choice) rather than True (the exploit verifier's) — no build
    output to clear, and a clean tree per report is not free on a Spark-sized
    checkout.

    Also drafts a JIRA-style ticket for the non-security version of the change:
    title, description, component, priority — with no CVE / vulnerability /
    exploit language, because the point is to file it through the normal
    contributor path where a public ticket describing the hole is the bug. This
    is text generation, not a JIRA API call — ``jira.enabled`` is not required,
    and the operator pastes the draft into whatever tracker the project uses.

    Borrows ``verifier.reviewer`` like the exploit verifier does — one
    description of how to reach the agent box, not three.

    ``enabled`` defaults True for the same reason the other two do: nothing here
    runs until the detail-page button presses it, and a second flag in front of
    a button press protected nothing the button doesn't already protect.
    """

    enabled: bool = True
    #: Override the reviewer's model. Empty means "use the verifier's model".
    model: str = ""
    #: Appended to the agent's argv, like ``verifier.extra_args``.
    extra_args: list[str] = Field(default_factory=list)
    #: One agent run, one branch, so the budget is the same as a single verifier
    #: branch. A read-only review is shorter than an exploit attempt, but leave
    #: room for a real read of the surrounding code.
    timeout_seconds: int = 1800
    #: How much of the report to hand the agent. Same default as the verifier.
    max_report_chars: int = 12_000
    #: Extra instructions for the patch-evaluating agent, from the operator.
    #: Appended after the report block, same ordering rule as the verifier's.
    prompt_addendum: str = ""
    #: Where the patch-eval checkout lives. A sibling of the verifier's and the
    #: exploit verifier's, so a pool thread running any of them widens each to
    #: its own worktree.
    workspace_subdir: str = "security-patch-eval"
    #: Whether to ``git clean -xdff`` before each run. Defaults False — this
    #: agent reads source, it doesn't build or run, so a clean tree per report is
    #: the cost the read-only verifier already decided not to pay.
    fresh_worktree: bool = False


class HardeningIdeasConfig(BaseModel):
    """Mine ordinary hardening / improvement ideas from CVE reports.

    Walks CVE-carrying reports the operator has not already mined, puts a
    coding agent in the checkout, and asks for non-security ideas worth filing
    the normal way — plus whether each still exists in the tree. Ideas land as
    :class:`~franktheunicorn.core.models.HardeningIdea` rows; each scanned
    report is stamped so a re-press does not re-issue.

    ``enabled`` defaults True for the same reason patch_eval does: nothing runs
    until the list/detail button presses it.
    """

    enabled: bool = True
    #: Override the reviewer's model. Empty means "use the verifier's model".
    model: str = ""
    extra_args: list[str] = Field(default_factory=list)
    timeout_seconds: int = 1800
    max_report_chars: int = 12_000
    #: Cap how many reports one bulk sweep pays for. A CVE backlog is hundreds;
    #: one press must not burn the day's budget. The next press picks up where
    #: this left off (scanned reports are stamped).
    max_reports_per_run: int = Field(default=20, gt=0)
    prompt_addendum: str = ""
    workspace_subdir: str = "security-hardening-ideas"
    fresh_worktree: bool = False


class IntroducedScanConfig(BaseModel):
    """Per-project config for the introduced-CVE scan (a scheduled check-in).

    On a cadence (daily / weekly / monthly), walks the project's recent changes
    and asks a coding agent whether any of them introduce a new CVE — given the
    context of the project's previously accepted and previously rejected CVE
    reports, so it doesn't re-report what the operator already ruled on. Each
    finding lands as a :class:`~franktheunicorn.core.models.SecurityReport` with
    ``source="introduced-scan"`` (a separate queue for triaging), and the scan
    then queues exploit verification on each — the agent that "launches its own
    instance of the project and tries to verify the vuln is really exploitable".

    Per-project, not operator-level: each project opts in with its own cadence,
    and the lookback / release-base differs per project. Defaults off: this is
    real money on a cadence, so it needs an explicit opt-in, the way the
    one-click fix and the deep verifier do.

    Daily looks at the last ``lookback_days`` (default 2) of commits on the
    default branch. Weekly and monthly look at the diff from the last final
    release tag to HEAD — "what shipped since the last cut" is the question at
    that cadence, and a two-day window misses a week's worth. The release-tag
    rule is the project's own (``release_tag_prefix`` / ``release_tag_pattern``).

    Borrows ``verifier.reviewer`` like the exploit verifier — one description of
    how to reach the agent box, not a fourth one. ``model`` overrides the
    reviewer's model; empty means "use the verifier's".
    """

    #: Off by default: a scheduled agent run on a cadence is real money, and the
    #: operator's consent is opting a project in. Nothing runs until this is true
    #: AND the cadence is due, so setting it true alone doesn't fire anything
    #: immediately — the next due check does.
    enabled: bool = False
    #: daily / weekly / monthly / month-end. Daily looks at the last
    #: ``lookback_days``; the rest at the diff from the last final release tag.
    #: month-end runs on the last day of each month (local time).
    cadence: str = "daily"
    #: Commits to consider on the daily cadence. Ignored on weekly/monthly.
    lookback_days: int = 2
    #: Hard cap on a single agent run. 8h by default — a real diff review is long.
    timeout_seconds: int = 28800
    #: Override the reviewer's model. Empty means "use the verifier's model".
    #: Ignored when ``models`` is non-empty (the list drives the attempts).
    model: str = ""
    #: Models to try, in order, until one produces findings or the timeline
    #: runs out. Empty means "use ``model``" (one attempt, the original
    #: behavior). When set, each model gets ``timeout_seconds`` per attempt
    #: and the whole gauntlet is capped by ``max_timeline_seconds``. A
    #: stronger model first and a faster one as fallback is the shape: the
    #: strong one catches what the fast one misses, and the fast one is cheap
    #: insurance when the strong one refuses or times out.
    models: list[str] = Field(default_factory=list)
    #: Wall-clock budget for all model attempts. 0 means no overall cap (each
    #: model gets ``timeout_seconds`` and the gauntlet runs until one succeeds
    #: or all are tried). When set, the scan stops trying more models once this
    #: many seconds have elapsed since the first attempt started — a soft cap
    #: checked between attempts, not a hard kill mid-run.
    max_timeline_seconds: int = Field(default=0, ge=0)
    #: Appended to the agent's argv, like ``verifier.extra_args``.
    extra_args: list[str] = Field(default_factory=list)
    #: Cap on findings filed per run. Each becomes a report + an exploit-verify
    #: queue, so this bounds the money and the queue depth of one run.
    max_findings: int = 20
    #: Queue ``verify_exploit`` on each finding (the "launch its own instance and
    #: verify it's really exploitable" step). On by default — that verification
    #: is the point of the scan. Turn off to file findings for triage without
    #: spending the exploit-verify budget.
    auto_verify: bool = True
    #: Also classify non-security bugs (correctness, logic, performance, API
    #: misuse, resource leaks) and propose a patch for each. The agent is already
    #: reviewing the diff, so asking it to also note non-security bugs and draft
    #: a fix is marginal extra output, not a second call. On by default — the
    #: operator asked for it, and the cost is the same agent run producing more
    #: JSON. Bugs land in a separate "Bug Review" queue so they don't drown the
    #: security backlog.
    detect_bugs: bool = True
    #: Cap on non-security bugs filed per run (same shape as ``max_findings``).
    max_bugs: int = 20
    #: Extra instructions for the scanning agent, from the operator.
    prompt_addendum: str = ""
    #: Where the scan checkout lives. A sibling of the verifier's and the exploit
    #: verifier's, so a pool thread running any of them widens each to its own
    #: worktree.
    workspace_subdir: str = "security-introduced-scan"


class VariantScanConfig(BaseModel):
    """Per-project config for the variant-analysis scan.

    On a cadence, one coding agent per confirmed past CVE (a valid
    :class:`~franktheunicorn.core.models.SecurityReport` with a dated
    ``introduced_commit``) hunts for the same bug pattern elsewhere. Each
    candidate lands as a SecurityReport with ``source="variant-scan"`` and is
    queued for verification (the second-pass false-positive gauntlet).

    Off by default — a scheduled agent run per CVE is real money. Borrows
    ``verifier.reviewer`` for the agent box.
    """

    #: Off by default: one agent run per confirmed CVE on a cadence is real money.
    enabled: bool = False
    #: daily / weekly / monthly. Weekly is the natural cadence — a variant hunt
    #: over the whole codebase doesn't change day to day.
    cadence: str = "weekly"
    #: Hard cap on the agent run per CVE. 4h — a whole-codebase variant hunt.
    timeout_seconds: int = 14400
    #: Override the reviewer's model. Empty means "use the verifier's model".
    model: str = ""
    #: Appended to the agent's argv, like ``verifier.extra_args``.
    extra_args: list[str] = Field(default_factory=list)
    #: Cap on variants filed per CVE per run. Each becomes a report + a verify
    #: queue, so this bounds the money and the queue depth of one run.
    max_variants_per_cve: int = 5
    #: Cap on how many past CVEs to variant-hunt in one run (the oldest-first
    #: slice of the valid-with-introduced-commit set).
    max_cves_per_run: int = 10
    #: Queue ``verify_security_report`` on each finding (the second-pass
    #: false-positive gauntlet). On by default — verification is the point.
    auto_verify: bool = True
    #: Extra instructions for the scanning agent, from the operator.
    prompt_addendum: str = ""
    #: Where the scan checkout lives. A sibling of the verifier's and the
    #: introduced scan's, so a pool thread running any of them widens each to
    #: its own worktree.
    workspace_subdir: str = "security-variant-scan"


class SecurityCveMatchConfig(BaseModel):
    """Config for tentatively matching pasted CVE ids to security reports.

    The operator pastes their currently-assigned-but-not-public CVEs (the id is
    known, the public record is not) and an agent tries to tie each to a
    :class:`~franktheunicorn.core.models.SecurityReport` already in the backlog.
    The link is tentative until the operator confirms or rejects it on the
    report page — a confirm writes the CVE id onto ``matched_cve_id``.

    No ``enabled`` flag: nothing runs until the operator pastes and presses
    Match, which is the consent. The one thing that must be configured is
    ``reviewer`` — which ``agent_cli_reviewers`` entry to borrow the CLI and
    remote config from. Defaults to the verifier's reviewer, so an install with
    the verifier working gets this working too.

    No checkout: the matcher reads report text, not code, so it runs the agent
    in a scratch cwd rather than a repo. One agent call per CVE.
    """

    #: Which ``agent_cli_reviewers`` entry to borrow the CLI and remote config from.
    reviewer: str = "claude"
    #: Override the reviewer's model. Empty means "whatever the reviewer uses".
    model: str = ""
    #: Appended to the agent's argv, like ``verifier.extra_args``.
    extra_args: list[str] = Field(default_factory=list)
    #: One agent call per CVE; matching is quicker than a deep verify, but the
    #: agent still reads a list of reports before it answers.
    timeout_seconds: int = 600
    #: How much of each candidate report's body to hand the agent. The matcher
    #: identifies the hole, not re-investigates it, so a shorter excerpt than the
    #: verifier's 12k is enough.
    max_report_chars: int = 1_500
    #: Cap on how many candidate reports to pass per CVE. A CVE is most likely to
    #: match a report already ruled valid or still in triage, so those go first;
    #: the cap is the cost control against a large backlog.
    max_reports: int = 50
    #: Extra instructions for the matching agent, from the operator.
    prompt_addendum: str = ""


class SecurityDuplicateConfig(BaseModel):
    """Config for "have I already got this one?" — see ``security.duplicates``.

    Weights rather than one threshold because the signals fail in different places.
    Body overlap alone calls every finding in a scanner bundle a duplicate of every
    other, since they share the boilerplate the tool emits. Title alone misses the
    six-callers-of-one-shared-helper case, where the titles name six different
    files. Paths alone tie together two unrelated bugs that live in the same big
    file. The defaults lean on titles and paths for that reason.

    On by default: it is local string comparison over rows already in the database,
    costs no API calls, and only ever writes a link plus its reasoning. It never
    sets ``status="duplicate"`` — that is a verdict and verdicts are the operator's.
    """

    enabled: bool = True
    #: Score above which a pair is linked. Tuned so the scanner-bundle case (many
    #: findings sharing boilerplate) stays below it and a genuine re-report clears
    #: it. Raise it if you are seeing links you don't agree with; the reasoning is
    #: stored on every link so you can see what pushed each one over.
    threshold: float = 0.62
    title_weight: float = 0.45
    body_weight: float = 0.25
    path_weight: float = 0.30
    #: The proposed patch, when both reports have one, is the strongest signal
    #: there is: same fix, same hole. Compared line-number- and context-blind,
    #: so the same patch against master and branch-3.5 still matches.
    patch_weight: float = 0.50
    #: Corroboration, not evidence: on a project like Spark half the backlog is
    #: "core", so a shared component nudges rather than scores.
    same_component_bonus: float = 0.05
    #: An identical title within one project is what a re-forwarded disclosure looks
    #: like. Turn off for a scanner whose titles are templated to the point of
    #: colliding between genuinely different findings.
    trust_identical_title: bool = True
    #: An identical patch (line numbers and context ignored) is identity, not
    #: similarity — the same finding re-scanned, possibly against another
    #: branch. Turn off for a scanner that emits a templated fix for everything.
    trust_identical_patch: bool = True
    #: Bound on the per-report comparison during triage, so one report's triage cost
    #: doesn't grow with the size of the backlog it lands in. The backfill command
    #: is not subject to this — it compares everything.
    max_candidates: int = 500

    @field_validator(
        "threshold",
        "title_weight",
        "body_weight",
        "path_weight",
        "patch_weight",
        "same_component_bonus",
    )
    @classmethod
    def must_be_a_fraction(cls, v: float) -> float:
        if not 0.0 <= v <= 1.0:
            msg = f"must be between 0 and 1, got {v}"
            raise ValueError(msg)
        return v

    @field_validator("max_candidates")
    @classmethod
    def candidates_must_be_positive(cls, v: int) -> int:
        if v <= 0:
            msg = "max_candidates must be positive"
            raise ValueError(msg)
        return v

    @model_validator(mode="after")
    def weights_must_not_all_be_zero(self) -> SecurityDuplicateConfig:
        """Otherwise every pair scores 0.0 and the feature silently never fires.

        Which would present as "duplicate detection doesn't work" with a config that
        looks deliberate — the failure mode this codebase has a rule about.
        """
        if self.title_weight + self.body_weight + self.path_weight + self.patch_weight <= 0:
            msg = (
                "at least one of title_weight/body_weight/path_weight/patch_weight "
                "must be non-zero, or nothing can ever score above the threshold"
            )
            raise ValueError(msg)
        return self


class SecurityFixAgentConfig(BaseModel):
    """Config for the one-click fix agent and the batch recheck.

    Both launch Cursor cloud agents (``security.fix_agent`` /
    ``security.recheck``): the fix agent applies the scanner's patch, scrubs
    the wording so neither the branch name nor the comments say "security",
    and pushes an innocuously-named branch to the operator's fork; the recheck
    asks one agent per project whether the last month of commits already fixed
    any untriaged reports.

    ``enabled`` defaults True for the same reason the verifier's does: nothing
    here fires without a button press, and the button is the consent. What it
    still needs is a Cursor API key in ``api_key_env`` — without one the
    buttons say so rather than failing silently.
    """

    enabled: bool = True
    #: Cursor model id for both agents. Discover valid ids with
    #: ``GET /v1/models``; the operator asked for Kimi.
    model: str = "kimi-k3"
    #: Env var holding the Cursor API key (Dashboard → API Keys).
    api_key_env: str = "CURSOR_API_KEY"
    #: ``owner/repo`` of the operator's fork of the project — the "origin" fix
    #: branches are pushed to and matched against. Empty means
    #: ``<github_username>/<project's repo name>``, which is the usual shape of
    #: a fork.
    fork: str = ""
    #: Appended after the untrusted report block, same ordering rule as the
    #: verifier's: operator text must not sit inside the region framed as
    #: untrusted data.
    prompt_addendum: str = ""
    #: Refuse to launch when the report text trips the prompt-injection
    #: patterns, rather than launching and recording the hit. Defaults False
    #: for the verifier's reason: a report *about* an injection quotes the
    #: payload, and those reports need fixing too. The blast radius here is a
    #: branch on the operator's fork — reviewable before merge, same as any
    #: other branch the agent could get wrong.
    refuse_on_injection: bool = False
    #: How far back the batch recheck looks for fixing commits.
    recheck_lookback_days: int = 30
    #: How long the worker waits on a recheck run before calling it stuck. A
    #: Spark-scale "read a month of history against forty reports" run is not
    #: fast.
    recheck_timeout_seconds: int = 3600


class SecurityBranchScanConfig(BaseModel):
    """Cost control for the two git-only backlog sweeps.

    See :mod:`franktheunicorn.security.branch_scan`. There is no ``enabled``
    here on purpose: both sweeps are a button press, which is the consent, and
    both borrow the verifier's checkout config — so the flag that would gate
    them already exists one level up and a second one would be the invisible
    half of two gates in series.

    Every knob is a bound on how much git gets run, because that is the only
    thing about these that is expensive.
    """

    #: How stale a branch's last commit can be and still be scanned. Wider than
    #: the verifier's 180 because the target is different: the verifier wants
    #: release lines somebody is shipping from, this wants the fix branch
    #: somebody pushed in February and forgot.
    branch_active_within_days: int = 365
    #: Branches examined per project, most-recently-committed first. Two
    #: ``git log`` calls each, so this is the wall-clock knob.
    max_branches: int = 300
    #: Commits read per topic branch (its own, versus the default branch).
    max_commits_per_branch: int = 200
    #: Commits read on the default branch. Deeper because the range is the whole
    #: project rather than one branch's handful, and a fix that landed on master
    #: three months ago is the case worth reaching.
    max_default_commits: int = 2000
    #: Paths one branch contributes to the weak path-overlap signal.
    max_paths_per_branch: int = 400
    #: Reports one already-fixed sweep will reverse-apply, highest priority
    #: first. The only bound on that half: every knob above caps the branch
    #: matcher, while the reverse-apply pass is two ``git apply --check`` calls
    #: per report at a 120s timeout each — a worst case of tens of hours on a
    #: 500-report backlog, with no config that shortened it and no way to stop it
    #: short of killing the worker. What it drops is logged rather than silently
    #: truncated.
    max_reports_per_scan: int = 250

    @field_validator(
        "branch_active_within_days",
        "max_branches",
        "max_commits_per_branch",
        "max_default_commits",
        "max_paths_per_branch",
        "max_reports_per_scan",
    )
    @classmethod
    def bounds_must_be_positive(cls, v: int) -> int:
        """Reject a zero or negative bound here, where the operator can see it.

        ``max_default_commits: 0`` is ``git log -n0``, which returns nothing and
        looks exactly like a project whose default branch has no matching commits
        — the sweep reports "0 matched" and the reason is a typo in YAML.
        """
        if v <= 0:
            msg = "security_triage.branch_scan bounds must be positive"
            raise ValueError(msg)
        return v


class SecurityCVEAPIConfig(BaseModel):
    """Config for the ASF CVE process API (cveprocess.apache.org) client.

    See :mod:`franktheunicorn.security.cve_api`. There is no ``enabled`` here,
    for the branch_scan reason: every call is a button press, which is the
    consent, and the button cannot do anything until the operator pastes a
    Bearer token — which is the other consent. Tokens are hours-lived and
    issued per PMC from ``/users/token`` after a browser login, so they live
    in the database (``CVEAPIToken``), not here: a secret you have to paste
    every few hours has no business in a file you edit by hand and commit by
    accident.

    The project → PMC mapping is *not* here either: it is
    ``ProjectConfig.cve_process_pmc``, one mapping in one place.
    """

    #: Root of the cveprocess service. A knob rather than a constant so a
    #: staging or testmode deployment can be pointed at instead of the live
    #: one without a code change.
    base_url: str = "https://cveprocess.apache.org"
    #: How old a pasted token may be before the UI labels it stale. A hint
    #: only — the service keeps tokens in its session store and gives no
    #: expiry metadata, so the real expiry signal is a 401, which deletes the
    #: row and asks for a fresh one.
    token_max_age_hours: int = 12

    @field_validator("token_max_age_hours")
    @classmethod
    def token_age_must_be_positive(cls, v: int) -> int:
        """A zero here would label every token stale the moment it is pasted."""
        if v <= 0:
            msg = "security_triage.cve_api.token_max_age_hours must be positive"
            raise ValueError(msg)
        return v


class SecurityTriageConfig(BaseModel):
    """Config for security report triage feature.

    On by default since 2026-08-28. It used to default off, on the general
    principle that optional features stay dark until asked for, and that turned
    out to be the wrong principle for this one. Nothing in here *does* anything
    until a report exists, and a report only exists because somebody pasted one,
    imported one, or configured an inbox — all of which are the ask. So the
    default was buying no safety and costing the specific failure this codebase
    keeps writing rules about: a maintainer who set ``enabled: true``, watched
    the feature stay dark for an unrelated reason, and had nothing to connect the
    two. See ``security.queue.queue_triage_on_request`` for the same argument
    reaching the same conclusion one gate earlier.

    Two things are *not* covered by this default, and neither is an oversight:

    ``sandbox_enabled`` stays off. It executes proof-of-concept code that a
    stranger emailed you, in a container, and no amount of "but the operator
    clicked a button" makes that a default. It also needs rootless Docker
    reachable from the worker, which most installs don't have.

    ``email.enabled`` stays off, for the dull reason that it cannot work without
    IMAP credentials. Defaulting it on would turn every worker cycle into a
    connection attempt to nowhere.
    """

    enabled: bool = True
    email: SecurityEmailConfig = Field(default_factory=SecurityEmailConfig)
    nvd_api_key_env: str = ""  # optional, for higher NVD rate limits
    #: Which model triages reports. Unset means ``llm_backends[0]``, which is the
    #: old behaviour exactly.
    #:
    #: Exists because ``llm_backends[0]`` is shared by three consumers that want
    #: different things: triage reads security reports and wants your strongest
    #: model, while shepherding and the per-PR ``llm_checks`` path run constantly and
    #: want the cheap local one. Without this, putting Cortex first to get good
    #: triage silently moved the other two onto it as well.
    llm_backend: LLMBackendConfig | None = None
    auto_triage: bool = True  # automatically run LLM triage on new reports
    #: Sandboxed POC execution. Stays off by default: this one runs code an
    #: attacker wrote. See the class docstring.
    sandbox_enabled: bool = False
    verifier: SecurityVerifierConfig = Field(default_factory=SecurityVerifierConfig)
    exploit_verify: ExploitVerifyConfig = Field(default_factory=ExploitVerifyConfig)
    patch_eval: PatchEvalConfig = Field(default_factory=PatchEvalConfig)
    hardening_ideas: HardeningIdeasConfig = Field(default_factory=HardeningIdeasConfig)
    cve_match: SecurityCveMatchConfig = Field(default_factory=SecurityCveMatchConfig)
    duplicates: SecurityDuplicateConfig = Field(default_factory=SecurityDuplicateConfig)
    fix_agent: SecurityFixAgentConfig = Field(default_factory=SecurityFixAgentConfig)
    branch_scan: SecurityBranchScanConfig = Field(default_factory=SecurityBranchScanConfig)
    cve_api: SecurityCVEAPIConfig = Field(default_factory=SecurityCVEAPIConfig)


class MergeabilityTriageConfig(BaseModel):
    """Who answers "is this PR close to mergeable?" for ``auto_review_policy: triage``.

    One cheap call per PR head (``review/mergeability.py``). ``backends`` is tried
    in order until one answers: ``"llm"`` means every ``llm_backends`` entry, any
    other name is an ``agent_cli_reviewers`` entry run as an LLM in a scratch dir
    (enabled or not; a usage-paused one is skipped).
    """

    backends: list[str] = Field(default_factory=lambda: ["llm"])
    max_diff_chars: int = Field(default=40_000, gt=0)


class ReviewRoundsConfig(BaseModel):
    """Re-review rounds (``review/rounds.py``): what a second, third, tenth
    review of the same PR is allowed to add.

    A round is one review of a head the previous round did not see. Every
    finding gets a frozen ref (``B1`` / ``M2`` / ``L3``: blocker, major, low)
    and the round it was found in, and each later round reads the earlier open
    findings against the current diff and marks them fixed, declined or still
    open rather than leaving them to be re-derived.

    ``enabled`` defaults on: the refs and the round counter cost nothing, and
    the two things that change what the operator sees are the reason the
    feature exists — a re-review that keeps finding fresh nits on code it has
    already read is the noise this stops. A held finding is kept and folded
    away with its reason, never deleted, and approving it releases it. Force
    Run Agents holds nothing back.
    """

    enabled: bool = True
    #: Rounds that may file every tier. After this many, a round files only
    #: ``critical`` findings (blockers-only) and the PR page says the loop is
    #: the operator's to settle.
    max_full_rounds: int = Field(default=3, ge=1)
    #: In round 2 and later, the least severity a *new* finding needs when the
    #: code it points at did not change since the previous round — the
    #: reviewer had its chance at that code. ``informational`` holds nothing.
    late_min_severity: Literal["critical", "important", "nit", "informational"] = "important"
    #: One model call per re-review round, only when earlier findings are
    #: still open: fixed / declined / still open for each (task
    #: ``review_followup``). Off leaves earlier findings as they were.
    followup: bool = True
    followup_max_diff_chars: int = Field(default=60_000, gt=0)
    followup_max_findings: int = Field(default=30, gt=0)


class ReviewWorthinessConfig(BaseModel):
    """Who answers "is this PR worth a full review?" for ``minimize_reviews: true``.

    One cheap call per PR head (``review/worthiness.py``), cached against the
    head + CI/review state so a PR is screened once, not once a cycle. The
    explicit ``backend`` exists so the screen can use a small cheap model while
    the review pipeline uses a bigger one; unset falls back to every
    ``llm_backends`` entry in order.
    """

    backend: LLMBackendConfig | None = None
    max_diff_chars: int = Field(default=12_000, gt=0)


class ZombieQueueConfig(BaseModel):
    """The closed-PR follow-up scan (``review/zombie.py``, the Zombie Queue tab).

    Walks a project's closed-but-unmerged PRs newest-first, keeps the ones whose
    JIRA ticket is still open, and asks the model whether the ticket and the fix
    still make sense and what the fix would need to land today.

    No ``enabled`` flag, on purpose: nothing here runs until somebody presses
    "Hunt for zombies" or runs ``manage.py find_zombie_prs``, and a project
    without ``jira.enabled`` has nothing for it to do. The knobs are budgets —
    the scan is bounded per run and resumes from a stored cursor, so these set
    how much of the backlog one press buys, not whether it runs.
    """

    #: Closed PRs examined per project per run. The listing is 100 per API call,
    #: so this is API calls as much as PRs — five pages is five calls.
    max_prs_per_run: int = 500
    #: LLM assessments per project per run. Each is one call with a diff in it;
    #: candidates past the budget are queued ``unassessed`` and taken newest-first
    #: next run.
    max_assessments_per_run: int = 20
    #: Diff characters handed to the model. The rest is cut with a marker.
    max_diff_chars: int = 40_000
    #: Conversation comments (newest) shown to the model as the closing context.
    max_comments: int = 6
    #: JIRA status names that mean the ticket is done with. Case-insensitive.
    jira_closed_statuses: list[str] = Field(
        default_factory=lambda: ["Closed", "Resolved", "Done", "Won't Fix", "Duplicate"]
    )
    #: Backend for the assessment. Falls back to ``llm_backends`` in order, then
    #: to resolved ``agent_cli_reviewers`` — the same fallthrough security triage
    #: uses, for the same reason: a deployment with a coding-agent CLI and no API
    #: key should still get an answer.
    llm_backend: LLMBackendConfig | None = None


class ForgeRegistryEntry(BaseModel):
    """A single forge instance the operator wants to talk to.

    Each project YAML references one of these by ``name``. ``type`` selects
    the client implementation (``github``, ``gitea``, ``forgejo``, ``gitlab``).
    Gitea and Forgejo share the same API and use the same client.
    """

    name: str
    type: str = "github"
    base_url: str = ""
    token: str = ""
    #: Optional separate credential for *posting* (reviews, comments, merges)
    #: as opposed to polling. Empty falls back to ``token``, so a single-token
    #: setup needs nothing here. Set it (via ``${ENV_VAR}``) when the account
    #: that reads PRs and the account that comments are deliberately different
    #: — e.g. a high-rate-limit app token for polling and a personal OAuth
    #: token for comments so they post under the operator's identity.
    post_token: str = ""
    #: Optional separate credential for the boot-time committer read
    #: (``committer_teams`` / ``committer_repos``, worker/committers.py). Team
    #: membership is visible only to an org member's token and the collaborator
    #: list only to a write-access one, which a polling app/bot token usually
    #: isn't — so point this at the operator's own token. Empty uses ``token``.
    committers_token: str = ""
    username: str = ""

    @property
    def posting_token(self) -> str:
        """The credential to use when writing to the forge: ``post_token`` if
        set, otherwise ``token``."""
        return self.post_token or self.token

    @field_validator("name")
    @classmethod
    def name_not_empty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            msg = "forge entry name must not be empty"
            raise ValueError(msg)
        return v

    @field_validator("type")
    @classmethod
    def type_must_be_known(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in KNOWN_FORGE_TYPES:
            msg = f"unknown forge type {v!r}; must be one of {', '.join(sorted(KNOWN_FORGE_TYPES))}"
            raise ValueError(msg)
        return v

    @model_validator(mode="after")
    def fill_default_base_url(self) -> ForgeRegistryEntry:
        """Apply the canonical base URL for the forge type, if unset.

        Gitea has no canonical hosted instance, so a base_url is required.
        """
        if not self.base_url:
            default = _DEFAULT_FORGE_BASE_URLS.get(self.type, "")
            if default:
                self.base_url = default
            elif self.type == "gitea":
                msg = f"forge {self.name!r} (type=gitea) requires base_url"
                raise ValueError(msg)
        return self


class MergeIntentConfig(BaseModel):
    """The intending-to-merge queue: PRs an approver has already said yes to.

    On by default. The only cost is one reviews read per PR the poller
    refreshes anyway, and the queue is empty until somebody approves
    something, so there is nothing for a flag to protect — turning it off is
    for an operator who wants that API call back (which also takes switching
    off both ``attention`` tabs: they share the read).
    """

    enabled: bool = True
    #: Forge logins whose approval or "LGTM pending CI" puts a PR in the
    #: queue. Empty means the operator alone (``github_username``); list
    #: several to track a co-maintainer's approvals too.
    approvers: list[str] = Field(default_factory=list)
    #: Refresh ``PullRequest.ci_status`` for queued PRs (and the operator's
    #: own) from the forge's check runs, so "pending CI" can be answered
    #: without opening the PR. One or two extra reads per queued PR.
    track_ci: bool = True

    @field_validator("approvers")
    @classmethod
    def approvers_normalised(cls, v: list[str]) -> list[str]:
        cleaned = [login.strip().lstrip("@") for login in v]
        return [login for login in cleaned if login]

    def approvers_for(self, operator_username: str) -> list[str]:
        """The effective approver list: configured, else the operator."""
        if self.approvers:
            return list(self.approvers)
        return [operator_username] if operator_username else []


class SmallOldConfig(BaseModel):
    """The "Small & Old" tab: small PRs opened a while ago that nobody touched.

    A filter over what the poller already keeps, so there is nothing for
    ``enabled`` to protect but the tab itself.
    """

    enabled: bool = True
    #: Largest diff that counts as small, ``additions + deletions``.
    max_lines: int = Field(default=50, ge=1)
    #: Opened at least this many days ago.
    min_age_days: int = Field(default=30, ge=0)
    #: No comment or review from anyone but the author (bots aside) in this
    #: many days. A PR nobody ever looked at always qualifies.
    quiet_days: int = Field(default=30, ge=0)


class SeekingReviewConfig(BaseModel):
    """The "Asking for Review" tab: the author keeps asking, nobody answers.

    An ask is an author comment that reads as a request for eyes ("gentle
    ping", "PTAL", "could someone take a look") or @-names somebody. Any
    comment or review from another person answers every ask before it.
    """

    enabled: bool = True
    #: Unanswered asks needed. 2 keeps only authors who asked again.
    min_asks: int = Field(default=1, ge=1)
    #: Days since the first unanswered ask.
    min_wait_days: int = Field(default=7, ge=0)


class AttentionConfig(BaseModel):
    """Who has looked at a PR and who is asking (scoring/attention.py)."""

    small_old: SmallOldConfig = Field(default_factory=SmallOldConfig)
    seeking_review: SeekingReviewConfig = Field(default_factory=SeekingReviewConfig)
    #: Extra logins that are not a person looking at the PR: a CI account, a
    #: triage bot with an ordinary user account. ``[bot]`` apps and the common
    #: ones are known already. Their comments are not "eyes", and an @-mention
    #: of one is not an ask.
    ignore_logins: list[str] = Field(default_factory=list)

    @field_validator("ignore_logins")
    @classmethod
    def logins_normalised(cls, v: list[str]) -> list[str]:
        cleaned = [login.strip().lstrip("@") for login in v]
        return [login for login in cleaned if login]


class TeamConfig(BaseModel):
    """The "My Team" tab: open PRs authored by the people you work with.

    A filter, not a routing queue — a teammate's PR stays in whatever queues it
    was routed to and also shows here, most recently updated first. Only PRs in
    configured projects can appear; frank never lists anything else.

    Listing someone is the whole opt-in. The watcher then treats a PR they
    authored as one somebody watched is waiting on and refreshes it within a
    minute of it moving (bounded by ``watch.max_refreshes_per_check``), instead
    of leaving it to the next poll. It costs nothing until one of their PRs
    moves, and their searches and notifications are not read: put them in
    ``watch.users`` for that.
    """

    #: Forge logins. Matched case-insensitively against the PR author; a
    #: leading ``@`` is dropped. The operator is not added — "Your PRs" is
    #: theirs — but may be listed.
    members: list[str] = Field(default_factory=list)

    @field_validator("members")
    @classmethod
    def members_normalised(cls, v: list[str]) -> list[str]:
        seen: set[str] = set()
        members: list[str] = []
        for raw in v:
            login = raw.strip().lstrip("@")
            if login and login.lower() not in seen:
                seen.add(login.lower())
                members.append(login)
        return members


class JudgeConfig(BaseModel):
    """Second-level review judge (review/judge.py), opt-in.

    A cheaper model re-reads the main backend's draft comments and drops the
    ones not worth posting — vague nits, malformed fragments, claims the diff
    does not support, near-duplicates. Off by default because it spends LLM
    calls on every review; enable it and (optionally) point it at a cheaper
    model than the one writing the reviews. Degrades to a no-op when no usable
    backend resolves, so enabling it can only trim findings, never block review.
    """

    enabled: bool = False
    #: Backend for the judge. ``None`` reuses the first review backend, so the
    #: judge works the moment it is enabled; set it to a cheaper model (e.g. a
    #: small qwen) to save cost and latency — judging is easier than reviewing.
    backend: LLMBackendConfig | None = None
    #: Tier B: re-check each finding the batch tier marks borderline with a
    #: focused, adversarial per-finding call.
    verify_borderline: bool = True
    #: Cap on tier-B verify calls per PR, so a flood of borderline findings
    #: cannot run up the bill.
    max_verify: int = 5
    #: Cap on tier-A per-finding re-asks (findings the batch left unruled —
    #: a small model often answers only the first comment of a batch). Beyond
    #: the cap an unruled finding is kept as-is: silence is never a rejection,
    #: so the cap bounds cost without dropping anything.
    max_reask: int = 5


#: The built-in difficulty tiers. ``standard`` is the review model — unset, it
#: *is* ``llm_backends[0]``; ``fast`` and ``reasoning`` fall back to it when
#: unset. ``thinking`` is a model that reasons before it answers (qwen3.8-27b
#: with thinking on, at llm.apache.org): unset, it falls back to ``reasoning``
#: and then ``standard``. Operators may define further tier names (e.g.
#: ``long-context``) and point tasks at them; an unconfigured custom tier also
#: falls back to standard.
TIER_FAST = "fast"
TIER_STANDARD = "standard"
TIER_REASONING = "reasoning"
TIER_THINKING = "thinking"
KNOWN_MODEL_TIERS: tuple[str, ...] = (TIER_FAST, TIER_STANDARD, TIER_REASONING, TIER_THINKING)

#: Fields a tier entry inherits from ``llm_backends[0]`` when it does not set
#: them: how to *reach* the model, not which model or how to sample it. So a
#: tier on the same gateway is one line (``fast: {model: qwen3-8b}``) while
#: ``temperature`` / ``max_tokens`` / ``extra_body`` stay the tier's own —
#: a thinking-mode toggle that suits one model is wrong for another.
TIER_INHERITED_FIELDS: tuple[str, ...] = (
    "provider",
    "base_url",
    "api_key_env",
    "transport",
    "cli_path",
    "acp_command",
    "cli_timeout_seconds",
    "reviewer",
    "max_parallel_requests",
    "max_tokens_per_minute",
)


class ModelRoutingConfig(BaseModel):
    """Which model handles which difficulty of task (config/model_routing.py).

    Difficulty used to live only in prompt text: every consumer called
    ``llm_backends[0]`` and a hard task (security triage, the zombie
    assessment) got the same model as a yes/no screen. Here a task names a
    *tier* and a tier names a model, so "use the 27B for triage and the 8B for
    the judge" is two lines of config rather than four nested ``backend:``
    blocks.

    Precedence at every call site: a feature's own explicit backend
    (``judge.backend``, ``security_triage.llm_backend``, ...) wins, then the
    routed tier, then whatever the site used before. With no ``tiers`` set,
    nothing routes and behaviour is exactly the pre-routing behaviour.
    """

    #: Tier name -> backend. Connection fields left unset are inherited from
    #: ``llm_backends[0]`` (see TIER_INHERITED_FIELDS).
    tiers: dict[str, LLMBackendConfig] = Field(default_factory=dict)
    #: Task -> tier overrides of the built-in defaults
    #: (``model_routing.TASK_DEFAULT_TIERS``). ``check:<name>`` addresses one
    #: llm_check; ``llm_check`` addresses all of them.
    tasks: dict[str, str] = Field(default_factory=dict)

    @field_validator("tasks")
    @classmethod
    def normalise_task_tiers(cls, v: dict[str, str]) -> dict[str, str]:
        return {str(k).strip(): str(t).strip().lower() for k, t in v.items()}

    @field_validator("tiers")
    @classmethod
    def normalise_tier_names(cls, v: dict[str, LLMBackendConfig]) -> dict[str, LLMBackendConfig]:
        return {str(k).strip().lower(): cfg for k, cfg in v.items()}


class WorkerPoolConfig(BaseModel):
    """How many bulk commands the worker runs at once.

    The worker used to be single-threaded: one command at a time, drained in the
    poll cycle's sleep window, so a 142-report verify import was days of serial
    agent time and parked PR polling the whole while. The pool runs N commands
    concurrently, each in its own checkout lane (a linked git worktree, via
    ``workspace_lane``), so concurrent verifications on the same repo don't
    clobber each other's ``git checkout`` of different branches.

    The main thread keeps running the poll cycle on the default lane; the
    interactive thread keeps handling button presses on the ``force-run`` lane;
    the pool handles everything else on ``bulk-0``..``bulk-N`` lanes. The atomic
    ``pending → running`` claim (``_claim_command``) is already safe across
    threads, so the pool is additive — set ``concurrency: 1`` to get the old
    single-threaded behaviour back.

    This is what makes a large import with ``--verify`` feasible: the import
    queues every report (no 25-report cap), and the pool drains them at N-wide
    instead of one-at-a-time. The poll cycle keeps running on the main thread, so
    PR polling is not parked while the backlog drains.
    """

    #: How many bulk commands run at once. 1 preserves the old single-threaded
    #: behaviour. 0 is treated as 1 — there is no "no pool" mode; the pool is the
    #: worker. Each thread holds its own DB connection and checkout lane.
    concurrency: int = 3

    #: How many PRs the poll cycle reviews at once, each on its own runner thread
    #: and checkout lane (``review-<n>``). The cycle used to review one at a time,
    #: and a Spark cycle of a few hundred refreshed PRs ran most of a day. LLM
    #: calls are additionally bounded per gateway by
    #: ``LLMBackendConfig.max_parallel_requests``, so this can exceed the gateway's
    #: limit — the runners overlap their forge fetches and context building with
    #: each other's model calls. 1 restores the old in-line, one-at-a-time cycle.
    review_concurrency: int = 10

    #: How many PRs the cycle *refreshes* at once — the per-PR forge reads (detail,
    #: files, comments, reviews, CI) and blame behind the poll, the mid-cycle
    #: open-PR sync and the own/mentioned-PR scan. That work is almost all network
    #: waits, and it used to run one PR at a time on the main thread while the
    #: review runners sat idle waiting for it. Kept well under GitHub's
    #: secondary-rate-limit comfort zone: the review runners make forge calls too.
    #: 1 restores the old serial refresh.
    refresh_concurrency: int = 4

    #: Threads that run the agent-CLI reviewers (``agent_cli_reviewers``), apart
    #: from the review runners. 0, the default, runs them inside each PR's review
    #: as before. A coding agent in a checkout takes minutes per PR where the LLM
    #: review takes seconds, so inline they held a review runner — and the cycle
    #: behind it — for the whole run. With N > 0 the cycle, the backfill and Force
    #: Run Agents do the LLM side only and leave the agent reviewers owed; N agent
    #: threads (checkout lanes ``agent-0``..) each take the next open PR that still
    #: owes an agent review — the operator's own first, then most recently
    #: updated — and run only those reviewers on it. A PR the gates turn away
    #: (settling, conflicted, wip, policy) is not asked about again for
    #: ``agent_retry_minutes`` unless its head moves.
    agent_concurrency: int = 0

    #: See ``agent_concurrency``.
    agent_retry_minutes: int = 30

    #: How often, in minutes, a running cycle re-searches for the operator's own
    #: PRs, the ones they reviewed, and the ones they're mentioned/assigned/
    #: requested on, refreshing whichever moved. It also runs at the start of
    #: every cycle. A Spark cycle runs for hours, and this used to run once, at
    #: the end of the poll phase — so a review request or a reply on your own PR
    #: could wait most of a day to show up. Each scan is three searches; only the
    #: PRs that changed cost per-PR reads.
    operator_scan_minutes: int = 10


class WatchedUserConfig(BaseModel):
    """One account whose involvement the worker keeps fresh, and how.

    ``source`` picks how activity that involves *user* is found:

    - ``notifications``: read that account's GitHub notifications (mentions,
      review requests, assignments, replies on their PRs) every
      ``watch.interval_seconds``. Fast and nearly free, but the notifications
      API only ever shows the *token owner's* inbox, and GitHub refuses it to
      fine-grained personal access tokens and GitHub App tokens — so ``token``
      must be a classic PAT (``notifications`` or ``repo`` scope) belonging to
      *user*. The search below still runs, every ``search_backstop_minutes``.
    - ``search``: the issue searches (``author:``, ``reviewed-by:``,
      ``involves:``) every ``worker_pool.operator_scan_minutes``. Works with any
      token, for any user, but lags GitHub's search index.
    - ``auto``: notifications if the token can read them and belongs to *user*,
      otherwise search; which one it settled on is logged once at startup.

    Queues and routing ("Your PRs", "Mentioned") stay the operator's
    (``github_username``) whoever is watched: watching another account keeps
    the PRs *it* is involved in refreshed, not routed as if they were yours.
    """

    #: GitHub login. Empty means the operator (``github_username``).
    user: str = ""
    source: Literal["auto", "notifications", "search"] = "auto"
    #: For notifications: a classic PAT belonging to *user*, normally
    #: ``${SOME_ENV_VAR}``. Empty uses the forge's polling token, which is only
    #: right when that token is *user*'s own.
    token: str = ""
    #: Which ``forges:`` entry this account lives on. Empty: searched on every
    #: forge, and notifications read from the one named ``github``.
    forge: str = ""

    @property
    def notifications_forge(self) -> str:
        return self.forge or "github"


class WatchConfig(BaseModel):
    """The worker's watcher thread: new, closed and involved-in PRs within a minute.

    Runs beside the poll cycle rather than in its turns. A cycle used to be the
    only thing that looked for change, and a Spark cycle runs for hours: a PR
    opened, closed, or that mentioned you could wait most of a day (or ten
    minutes, between the cycle's own turns). Every ``interval_seconds`` the
    watcher asks each project's forge what changed since it last asked — one
    request, and a free 304 when nothing did — then ingests new PRs, closes
    merged and closed ones, refreshes changes to PRs a watched user is involved
    in, and reads the notifications of each ``source: notifications`` user.
    Other changes are left to the cycle's poll, as before: on Spark a full
    refresh of everything that moves would spend most of the hourly API quota.
    """

    #: Seconds between checks. 0 turns the watcher off and leaves change
    #: detection to the cycle (the mid-cycle open-PR sync and operator scan).
    interval_seconds: int = 60
    #: Accounts to watch. The operator is always watched (``source: auto``
    #: unless listed here with another source): listing a co-maintainer must not
    #: quietly stop the searches the "Your PRs" queue is built on.
    users: list[WatchedUserConfig] = Field(default_factory=list)
    #: For a user read through notifications, how often the searches still run
    #: — they are what find the *whole* set (notifications only say what moved),
    #: and a push to a PR you reviewed raises no notification at all. The same
    #: as ``worker_pool.operator_scan_minutes`` by default, so notifications are
    #: speed on top of the searches rather than a replacement for them; raise it
    #: once you trust them.
    search_backstop_minutes: int = 10
    #: Changed PRs one check refreshes per project; the rest wait for the poll.
    max_refreshes_per_check: int = 20

    @field_validator("interval_seconds", "search_backstop_minutes", "max_refreshes_per_check")
    @classmethod
    def not_negative(cls, v: int) -> int:
        if v < 0:
            msg = "watch intervals and limits must not be negative"
            raise ValueError(msg)
        return v

    def users_for(self, operator_username: str) -> list[WatchedUserConfig]:
        """The configured users with the operator filled in and always present,
        deduplicated by (forge, login); the operator first."""
        operator = operator_username.strip().lower()
        configured = list(self.users)
        if operator and not any(
            (u.user.strip() or operator).lower() == operator for u in configured
        ):
            configured.insert(0, WatchedUserConfig())
        seen: set[tuple[str, str]] = set()
        resolved: list[WatchedUserConfig] = []
        for entry in configured:
            login = (entry.user or operator_username).strip()
            if not login or (entry.forge, login.lower()) in seen:
                continue
            seen.add((entry.forge, login.lower()))
            resolved.append(entry.model_copy(update={"user": login}))
        resolved.sort(key=lambda u: u.user.lower() != operator)
        return resolved


class OperatorConfig(BaseModel):
    """Top-level operator config loaded from operator.yaml."""

    github_username: str = ""
    review_style: str = "direct but kind"
    personality: str = "frank"
    #: Handles that may stay a live ``@``-mention in a posted review. Everything
    #: else frank posts is backtick-quoted first (``backends/mentions.py``), so a
    #: model's or a quoted contributor's ``@handle`` notifies nobody. The key
    #: name matches Apache Magpie's ``mention_allowlist`` so a project running
    #: both tools keeps one list. Empty by default: the review itself already
    #: notifies the author and every subscriber.
    mention_allowlist: list[str] = Field(default_factory=list)
    auto_post: bool = False
    poll_interval_seconds: int | None = None
    log_level: str = "INFO"
    digest_email: str = ""
    digest_enabled: bool = False
    alerts: AlertsConfig = Field(default_factory=AlertsConfig)
    workspaces: dict[str, object] = Field(default_factory=dict)
    coderabbit: CodeRabbitConfig = Field(default_factory=CodeRabbitConfig)
    # Legacy single Claude-CLI reviewer. Still accepted for backwards compat;
    # promoted into ``agent_cli_reviewers`` below (see assemble_agent_cli_registry).
    claude_cli: ClaudeCLIConfig = Field(default_factory=ClaudeCLIConfig)
    # Generalized agent-CLI reviewer registry. Seeded with claude/codex/pi,
    # each "auto" (runs only when its binary is installed). Operators override
    # an entry by ``name`` or append their own agents.
    agent_cli_reviewers: list[AgentCLIReviewerConfig] = Field(
        default_factory=_default_agent_cli_reviewers
    )
    # Runtime cache for the PATH-resolved agent reviewer set (see
    # worker.runner.resolve_agent_cli_reviewers). Populated once at worker
    # startup so per-PR processing doesn't re-probe ``shutil.which``. Excluded
    # from serialization/equality (PrivateAttr); ``None`` means "not resolved".
    _resolved_agent_cli_reviewers: list[AgentCLIReviewerConfig] | None = PrivateAttr(default=None)
    snowflake_review: SnowflakeReviewConfig = Field(default_factory=SnowflakeReviewConfig)
    agent_feedback: AgentFeedbackConfig = Field(default_factory=AgentFeedbackConfig)
    sentry: SentryConfig = Field(default_factory=SentryConfig)
    perplexity: PerplexityConfig = Field(default_factory=PerplexityConfig)
    fine_tuning: FineTuningConfig = Field(default_factory=FineTuningConfig)
    security_triage: SecurityTriageConfig = Field(default_factory=SecurityTriageConfig)
    worker_pool: WorkerPoolConfig = Field(default_factory=WorkerPoolConfig)
    watch: WatchConfig = Field(default_factory=WatchConfig)
    zombie_queue: ZombieQueueConfig = Field(default_factory=ZombieQueueConfig)
    mergeability_triage: MergeabilityTriageConfig = Field(default_factory=MergeabilityTriageConfig)
    review_worthiness: ReviewWorthinessConfig = Field(default_factory=ReviewWorthinessConfig)
    merge_intent: MergeIntentConfig = Field(default_factory=MergeIntentConfig)
    team: TeamConfig = Field(default_factory=TeamConfig)
    attention: AttentionConfig = Field(default_factory=AttentionConfig)
    # Multiple LLM backends can run in parallel. Each produces findings
    # independently; results are combined and deduped via anti-patterns.
    llm_backends: list[LLMBackendConfig] = Field(default_factory=list)

    # Second-level judge that screens draft comments before they become drafts.
    judge: JudgeConfig = Field(default_factory=JudgeConfig)

    #: Difficulty-tiered model selection: fast / standard / reasoning (and any
    #: custom tier), each task routed to one. See ModelRoutingConfig.
    model_routing: ModelRoutingConfig = Field(default_factory=ModelRoutingConfig)

    # Legacy single-backend field — still accepted for backwards compat.
    # If set and llm_backends is empty, it is promoted into llm_backends.
    llm: LLMBackendConfig | None = Field(default=None, exclude=True)

    # --- Unified config fields (formerly in .env) ---
    # These make operator.yaml the single source of truth.
    # Secret values should use ${ENV_VAR} syntax.
    mock_mode: bool = False
    data_dir: str = ""  # empty = default (BASE_DIR/data)
    fixtures_dir: str = ""  # empty = default (config/fixtures)
    repos_dir: str = ""  # empty = default (data/repos)
    projects_dir: str = ""  # empty = default (config/active/projects)
    github_token: str = ""  # typically "${FRANK_GITHUB_TOKEN}"
    #: Optional separate credential for posting (reviews, comments, merges).
    #: Empty falls back to ``github_token``. Carried into the synthesized
    #: default ``github`` forge entry's ``post_token`` (see ForgeRegistryEntry),
    #: so a single-GitHub operator can split polling from posting without
    #: writing a full ``forges:`` block. Use ``${ENV_VAR}`` for the value.
    github_post_token: str = ""
    #: Optional separate credential for reading committer teams/repos at boot.
    #: Empty falls back to ``github_token``. Carried into the synthesized
    #: default ``github`` forge entry's ``committers_token``.
    github_committers_token: str = ""
    email: EmailConfig = Field(default_factory=EmailConfig)

    # Multi-forge registry. Each entry is a named forge instance (a GitHub
    # account, a Codeberg account, a self-hosted Gitea/GitLab, ...). Project
    # YAMLs reference an entry by ``name`` via their ``forge:`` field. If
    # left empty, a default ``github`` entry is synthesized from the legacy
    # ``github_token``/``github_username`` fields.
    forges: list[ForgeRegistryEntry] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def inherit_tier_connection(cls, data: object) -> object:
        """Fill each ``model_routing.tiers`` entry's unset connection fields
        from ``llm_backends[0]`` (or the legacy ``llm:``).

        Done on the raw mapping, before validation, because afterwards an unset
        ``provider`` and an explicit ``provider: stub`` are indistinguishable.
        """
        if not isinstance(data, dict):
            return data
        routing = data.get("model_routing")
        if not isinstance(routing, dict) or not isinstance(routing.get("tiers"), dict):
            return data
        base: object = None
        backends = data.get("llm_backends")
        if isinstance(backends, list) and backends:
            base = backends[0]
        elif data.get("llm") is not None:
            base = data.get("llm")
        if isinstance(base, LLMBackendConfig):
            base = base.model_dump()
        if not isinstance(base, dict):
            return data
        tiers: dict[object, object] = {}
        for name, tier in routing["tiers"].items():
            # A tier naming a different provider is a different connection
            # altogether; borrowing base_url/key from another provider is wrong.
            own_provider = isinstance(tier, dict) and "provider" in tier
            if isinstance(tier, dict) and (
                not own_provider
                or str(tier["provider"]).strip().lower()
                == str(base.get("provider", "")).strip().lower()
            ):
                merged = {f: base[f] for f in TIER_INHERITED_FIELDS if f in base}
                merged.update(tier)
                tier = merged
            tiers[name] = tier
        return {**data, "model_routing": {**routing, "tiers": tiers}}

    @model_validator(mode="after")
    def migrate_legacy_llm(self) -> OperatorConfig:
        """Promote legacy ``llm:`` config into ``llm_backends`` list."""
        if self.llm is not None and not self.llm_backends:
            self.llm_backends = [self.llm]
            self.llm = None
        return self

    @model_validator(mode="after")
    def assemble_agent_cli_registry(self) -> OperatorConfig:
        """Seed default agent reviewers and promote legacy ``claude_cli``.

        Mirrors the ``llm:`` promotion so v1 configs keep working:

        * Any of the seeded ``claude``/``codex``/``pi`` reviewers missing
          from an operator-supplied list are appended (so a user who lists
          one custom agent still gets auto-detection of the built-ins).
        * A meaningfully-configured legacy ``claude_cli`` block is promoted
          into the registry as the ``claude`` entry, replacing the seed so
          the two never double-run (dedupe by name).
        """
        seeds = _default_agent_cli_reviewers()
        by_name = {rc.name: rc for rc in self.agent_cli_reviewers}
        for seed in seeds:
            if seed.name not in by_name:
                self.agent_cli_reviewers.append(seed)
                by_name[seed.name] = seed
                continue
            # Field-level merge, not just entry-level. operator.yaml says "Entries
            # merge by name with the built-in defaults, so you can override just
            # one" — and this only ever appended *missing names*, so
            # `- name: codex` plus one field replaced the seed outright and lost
            # prompt_mode="subcommand": the reviewer was invoked as `codex -p
            # <prompt>` instead of `codex exec <prompt>` and produced nothing.
            #
            # model_fields_set is what makes this safe: only fields the operator
            # didn't write are filled, so an explicit `model: ""` still means
            # "pass no flag".
            _fill_unset_reviewer_fields(by_name[seed.name], seed)

        # A second model on a seeded binary is a different name, so the merge
        # above never sees it. Fill from the seed that owns that binary —
        # otherwise ``cursor-agent-k3-max`` with ``command: cursor-agent`` runs
        # without ``--trust`` and exits 1 on the first checkout. Match the
        # original seeds, not the registry: an override that points the
        # ``cursor-agent`` *name* at ``command: cursor`` must not become the
        # template for every other entry that still execs ``cursor-agent``.
        seed_names = {seed.name for seed in seeds}
        # By basename: an operator whose service PATH lacks ~/.local/bin writes
        # ``command: /home/op/.local/bin/claude``, and that entry must inherit the
        # claude seed's trust and read-only flags as much as a bare ``claude``.
        # And anywhere in the argv, so ``uv run claude`` inherits them too.
        seeds_by_binary = {PurePath(seed.cli_argv[0]).name: seed for seed in seeds}
        for entry in self.agent_cli_reviewers:
            if entry.name in seed_names:
                continue
            binary = agent_binary_in(entry.cli_argv, seeds_by_binary)
            if binary:
                _fill_unset_reviewer_fields(entry, seeds_by_binary[binary])

        # Promote iff the operator actually provided a ``claude_cli:`` block.
        # ``model_fields_set`` distinguishes "explicitly configured" (even
        # ``claude_cli: {enabled: false}``) from "never set" (the seed default
        # object), so an explicit disable survives as ``enabled=False`` instead
        # of silently reverting to the "auto" seed and auto-running Claude.
        legacy = self.claude_cli
        if "claude_cli" in self.model_fields_set:
            # The legacy block's own setting first, then an explicit one on the
            # entry being replaced, so an opt-out written in either place holds.
            readonly = legacy.readonly_args
            if readonly is None:
                readonly = next(
                    (
                        rc.readonly_args
                        for rc in self.agent_cli_reviewers
                        if rc.name == "claude" and "readonly_args" in rc.model_fields_set
                    ),
                    list(CLAUDE_READONLY_ARGS),
                )
            promoted = AgentCLIReviewerConfig(
                name="claude",
                enabled=legacy.enabled,
                cli_path=legacy.cli_path,
                model=legacy.model,
                prompt_mode="flag",
                prompt_arg="-p",
                readonly_args=list(readonly),
                extra_args=list(legacy.extra_args),
                timeout_seconds=legacy.timeout_seconds,
                max_diff_chars=legacy.max_diff_chars,
                remote=legacy.remote,
            )
            # Replace the seeded "claude" entry in place (dedupe by name).
            self.agent_cli_reviewers = [
                promoted if rc.name == "claude" else rc for rc in self.agent_cli_reviewers
            ]
        return self

    @model_validator(mode="after")
    def synthesize_default_forge(self) -> OperatorConfig:
        """Auto-create a ``github`` forge entry from legacy fields if missing.

        Preserves backward compatibility with operator.yaml files written
        before the multi-forge registry existed.
        """
        if not self.forges and self.github_token:
            self.forges = [
                ForgeRegistryEntry(
                    name="github",
                    type="github",
                    base_url=_DEFAULT_FORGE_BASE_URLS["github"],
                    token=self.github_token,
                    post_token=self.github_post_token,
                    committers_token=self.github_committers_token,
                    username=self.github_username,
                )
            ]
        return self

    @model_validator(mode="after")
    def forge_names_unique(self) -> OperatorConfig:
        """Reject duplicate forge ``name`` entries — projects pick by name."""
        seen: set[str] = set()
        for entry in self.forges:
            if entry.name in seen:
                msg = f"duplicate forge name in registry: {entry.name!r}"
                raise ValueError(msg)
            seen.add(entry.name)
        return self

    @model_validator(mode="after")
    def forge_tokens_set(self) -> OperatorConfig:
        """Fail fast when a forge entry's token resolved to empty.

        Tokens come from ``${VAR}`` substitution at YAML load time; an
        empty value almost always means the referenced env var is not
        set. Surface that here rather than waiting for a 401 from the
        forge API. Bypassed when ``mock_mode`` is true.
        """
        if self.mock_mode:
            return self
        missing = [e.name for e in self.forges if not e.token]
        if missing:
            msg = (
                f"forge entries with empty token (env var likely unset): "
                f"{', '.join(missing)}. "
                f"Set the referenced ${{...}} variables in .env, or enable "
                f"mock_mode for offline use."
            )
            raise ValueError(msg)
        return self

    @field_validator("poll_interval_seconds")
    @classmethod
    def poll_interval_must_be_positive(cls, v: int | None) -> int | None:
        if v is not None and v <= 0:
            msg = "poll_interval_seconds must be positive"
            raise ValueError(msg)
        return v

    @field_validator("github_username")
    @classmethod
    def github_username_valid(cls, v: str) -> str:
        v = v.strip()
        if v and not GITHUB_NAME_PATTERN.match(v):
            msg = "github_username contains invalid characters"
            raise ValueError(msg)
        return v

    @field_validator("log_level")
    @classmethod
    def log_level_valid(cls, v: str) -> str:
        v = (v or "INFO").strip().upper()
        valid = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "NOTSET"}
        if v not in valid:
            msg = f"log_level must be one of {sorted(valid)}, got {v!r}"
            raise ValueError(msg)
        return v


class ContextConfig(BaseModel):
    """Optional full-file and first-party-import context for review prompts.

    When enabled, the drafter reads the local checkout and includes the full
    contents of changed files (when they fit ``per_file_token_cap``) and the
    first-party modules they import — up to ``total_token_budget`` total.
    Tokens are estimated cheaply as ``len(text) // 4``; the budget leaves
    headroom for that approximation.
    """

    include_full_file: bool = True
    include_first_party_imports: bool = True
    total_token_budget: int = 4000
    per_file_token_cap: int = 2000
    import_depth: int = 1
    package_roots: list[str] = Field(default_factory=list)

    @field_validator("total_token_budget", "per_file_token_cap")
    @classmethod
    def budget_must_be_positive(cls, v: int) -> int:
        if v <= 0:
            msg = "must be positive"
            raise ValueError(msg)
        return v

    @field_validator("import_depth")
    @classmethod
    def import_depth_in_range(cls, v: int) -> int:
        if v < 0:
            msg = "import_depth must be >= 0"
            raise ValueError(msg)
        if v > 1:
            logger.warning(
                "import_depth=%d requested; v1 resolver only walks one level (treating as 1)",
                v,
            )
        return v


class TestAutoBuildConfig(BaseModel):
    """Auto-build instructions used when no prebuilt image or Dockerfile is given."""

    __test__ = False  # not a pytest test class

    base_image: str = "python:3.12-slim"
    requirements_files: list[str] = Field(default_factory=list)
    setup_commands: list[str] = Field(default_factory=list)


_KNOWN_TEST_RESOURCE_TIERS = {"heavy", "standard", "light"}


class TestExecutionConfig(BaseModel):
    """Per-project differential test runner config (§9 of master design).

    Three mutually exclusive image sources, checked in order:
      1. ``container_image`` — use a prebuilt image as-is.
      2. ``dockerfile``      — path inside the repo to a Dockerfile to build.
      3. ``auto_build``      — generate a Dockerfile from base + requirements.

    If none are set and ``enabled`` is true, the runner falls back to
    ``python:3.12-slim`` (suitable only for projects with zero deps).
    """

    __test__ = False  # not a pytest test class

    enabled: bool = False
    container_image: str | None = None
    dockerfile: str | None = None
    auto_build: TestAutoBuildConfig | None = None
    resource_tier: str = "standard"
    test_command: str = "python -m pytest {tests} --tb=short -q"
    workdir: str = "/workspace"
    env: dict[str, str] = Field(default_factory=dict)
    #: Only identified tests matching one of these fnmatch globs are passed to
    #: test_command (Spark's src/test/ Scala files mean nothing to pytest).
    #: Empty runs every identified test.
    test_globs: list[str] = Field(default_factory=list)
    #: Named build contexts for ``dockerfile`` (``COPY --from=<name>``), as
    #: repo-relative paths. Set, the image is built with ``docker buildx``.
    build_contexts: dict[str, str] = Field(default_factory=dict)
    #: Runs in the checkout before test_command, offline, as the operator's uid.
    #: Dependencies come from a cache warm_command filled from the *base*
    #: checkout with network on, mounted read-only and copied into $HOME, so PR
    #: code never gets network. A PR adding a dependency fails the build.
    build_command: str | None = None
    #: Defaults to build_command. Re-run when warm_key_files' content changes.
    warm_command: str | None = None
    warm_key_files: list[str] = Field(default_factory=list)
    #: Extra env for the offline build/test container only.
    offline_env: dict[str, str] = Field(default_factory=dict)
    build_timeout_seconds: int = 90 * 60

    @field_validator("resource_tier")
    @classmethod
    def resource_tier_valid(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in _KNOWN_TEST_RESOURCE_TIERS:
            msg = f"resource_tier must be one of {sorted(_KNOWN_TEST_RESOURCE_TIERS)}, got {v!r}"
            raise ValueError(msg)
        return v

    @field_validator("workdir")
    @classmethod
    def workdir_must_be_absolute(cls, v: str) -> str:
        if not v.startswith("/"):
            msg = "workdir must be an absolute path"
            raise ValueError(msg)
        return v

    @model_validator(mode="after")
    def build_needs_a_warm_key(self) -> TestExecutionConfig:
        # With no key files the key never changes, so the cache never re-warms and
        # every dependency bump after the first warm fails offline as "infra".
        if self.build_command and not self.warm_key_files:
            msg = "tests: build_command needs warm_key_files (the build files to key the cache on)"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def exactly_one_image_source(self) -> TestExecutionConfig:
        sources = [
            ("container_image", self.container_image is not None),
            ("dockerfile", self.dockerfile is not None),
            ("auto_build", self.auto_build is not None),
        ]
        set_sources = [name for name, present in sources if present]
        if len(set_sources) > 1:
            msg = (
                "tests: only one of container_image, dockerfile, auto_build "
                f"may be set (got: {', '.join(set_sources)})"
            )
            raise ValueError(msg)
        return self


class CalibrationConfig(BaseModel):
    """Post-check severity calibration — combat LLM "everything is critical" inflation.

    Mantis's ``/mantis-calibrate`` scores each finding numerically and
    surfaces the most critical rather than spewing thousands of "criticals".
    franktheunicorn's findings are categorical with no cap, so a check that
    flags eight "critical" findings surfaces all eight. This scores each
    finding 1-10 from severity, confidence, and evidence, then caps to the
    top-N per check — applied as a post-check filter before draft creation.

    On by default. Turn off to pass every finding through (the operator
    wants to see all of them, e.g. a high-stakes PR).
    """

    enabled: bool = True
    #: Drop findings below this score (1-10). 3 keeps mediums and above,
    #: drops low/informational and low-confidence nits.
    min_score: float = 3.0
    #: Cap findings per check to this many (highest score first). 0 = no cap.
    max_findings: int = 5

    @field_validator("min_score")
    @classmethod
    def min_score_valid(cls, v: float) -> float:
        if not 1.0 <= v <= 10.0:
            msg = f"calibration.min_score must be 1-10, got {v}"
            raise ValueError(msg)
        return v

    @field_validator("max_findings")
    @classmethod
    def max_findings_valid(cls, v: int) -> int:
        if v < 0:
            msg = f"calibration.max_findings must be >= 0, got {v}"
            raise ValueError(msg)
        return v


#: What a plain descriptor string puts between an area's label and the rest of
#: its sentence ("ML vectors — the ml.linalg Vector UDT ...").
_AREA_NAME_SEPARATORS: tuple[str, ...] = (" — ", " – ", " -- ", " - ", ": ")  # noqa: RUF001
#: A label has to fit a dashboard badge.
_AREA_NAME_MAX_CHARS = 60


def _area_name_from_descriptor(text: str) -> str:
    """A short label for a descriptor: what stands before its first dash or colon."""
    cuts = [i for i in (text.find(sep) for sep in _AREA_NAME_SEPARATORS) if i > 0]
    name = text[: min(cuts)] if cuts else text
    return name[:_AREA_NAME_MAX_CHARS].strip()


class AreaOfInterest(BaseModel):
    """One ``review_areas_of_interest`` entry: something to check a PR against.

    Two spellings. A plain string is a descriptor for the reviewer and nothing
    else::

        - "iceberg/** — Iceberg integration, flag for extra consideration"

    It is shown to the model, which decides for itself whether a PR touches it.
    A mapping can also carry matchers::

        - name: "UDF transpilation"
          description: "Python UDF to Catalyst lowering; ask about ANSI and NULL parity."
          paths: ["python/pyspark/sql/transpile.py", "*Transpil*"]
          keywords: ["transpil", "SPARK-54783"]
          title_keywords: ["ConvertToCatalyst"]
          labels: []
          weight: 30
          auto_review: true

    and is then matched deterministically (``scoring/areas.py``) against the
    PR's changed files, title, description and labels. A match:

    - adds the ``area_of_interest`` points to the interest score;
    - is stored on the row and shown on the dashboard (a badge per area, the
      "Areas of Interest" tab) with the pattern or keyword that produced it;
    - is pointed out to the reviewer, with ``description`` as what to weigh;
    - with ``auto_review``, earns the full review by itself.

    Every entry, matched or not, is still listed to the reviewer as before.
    """

    #: Short label: the badge text. A plain string's is cut from its start.
    name: str = ""
    #: What to weigh when a PR touches the area. For a plain string, the string.
    description: str = ""
    #: Changed-file patterns. A prefix (``sql/catalyst/``), or an ``fnmatch``
    #: glob when it has ``*``, ``?`` or ``[`` — ``*`` crosses ``/``, so
    #: ``*Decommission*`` matches the name anywhere in the tree. Quote globs in
    #: YAML: a bare leading ``*`` is an alias.
    paths: list[str] = Field(default_factory=list)
    #: Words to find in the title or description: case-insensitive, at the
    #: start of a word (``scoring.areas.keyword_in``), so ``transpil`` covers
    #: transpile / transpiler / ``TranspiledPythonUDF`` and ``connect`` does
    #: not fire on "disconnect". For what is a signal wherever it is written:
    #: an umbrella ticket id, a function or class name.
    keywords: list[str] = Field(default_factory=list)
    #: The same, in the title only. For an ordinary word ("decommission",
    #: "OOM") that descriptions mention in passing but titles only use when
    #: the PR is about it.
    title_keywords: list[str] = Field(default_factory=list)
    #: Forge labels the PR carries, case-insensitive.
    labels: list[str] = Field(default_factory=list)
    #: Interest-score points for a match, 0-100. Unset is the signal's default
    #: (``scoring.signals.WEIGHTS["area_of_interest"]``). Several matching
    #: areas score as the largest of them, not the sum.
    weight: int | None = None
    #: A matching PR earns the full review by itself, under every
    #: ``auto_review_policy`` but ``none``: with ``mentioned_or_authored`` it
    #: need not involve you, and with ``triage`` or ``minimize_reviews`` it
    #: does not wait on the model's verdict. Off by default, so that writing
    #: an area down never starts spending: a broad one (every PySpark change)
    #: is worth a badge long before it is worth a standing order for reviews.
    #: Without it the review is decided as it was before — the triage and the
    #: worthiness screen are still shown every area and can say yes.
    auto_review: bool = False

    @model_validator(mode="before")
    @classmethod
    def _accept_descriptor(cls, data: object) -> object:
        if isinstance(data, str):
            text = data.strip()
            return {"name": _area_name_from_descriptor(text), "description": text}
        if isinstance(data, dict):
            # A typo'd matcher (``path:`` for ``paths:``) leaves an area that can
            # never match, and pydantic drops the key without a word.
            unknown = sorted(str(key) for key in set(data) - set(cls.model_fields))
            if unknown:
                logger.warning(
                    "review_areas_of_interest entry %r has unrecognised key(s) %s; they "
                    "configure nothing. Known keys: %s",
                    data.get("name") or data.get("description") or "(unnamed)",
                    ", ".join(unknown),
                    ", ".join(cls.model_fields),
                )
        return data

    @field_validator("paths", "keywords", "title_keywords", "labels", mode="before")
    @classmethod
    def _string_list(cls, v: object) -> object:
        if v is None:
            return []
        if isinstance(v, str):
            v = [v]
        if isinstance(v, (list, tuple)):
            return [s for s in (str(item).strip() for item in v) if s]
        return v

    @field_validator("name", "description")
    @classmethod
    def _stripped(cls, v: str) -> str:
        return v.strip()

    @field_validator("weight")
    @classmethod
    def _weight_valid(cls, v: int | None) -> int | None:
        if v is not None and not 0 <= v <= 100:
            msg = f"review_areas_of_interest weight must be 0-100, got {v}"
            raise ValueError(msg)
        return v

    @model_validator(mode="after")
    def _named(self) -> AreaOfInterest:
        if not self.name and self.description:
            self.name = _area_name_from_descriptor(self.description)
        if not self.name:
            msg = "a review_areas_of_interest entry needs a name (the dashboard badge text)"
            raise ValueError(msg)
        return self

    @property
    def has_matchers(self) -> bool:
        """Whether the area can match deterministically at all."""
        return bool(self.paths or self.keywords or self.title_keywords or self.labels)

    @property
    def descriptor(self) -> str:
        """The area as one line of prompt text.

        A plain string comes back as it was written. A mapping reads
        ``name — description``, unless the description already leads with the
        name.
        """
        if not self.description:
            return self.name
        if self.description.startswith(self.name):
            return self.description
        return f"{self.name} — {self.description}"


class ProjectConfig(BaseModel):
    """Per-project config loaded from a YAML file in the projects directory."""

    owner: str
    repo: str
    # Name of the forge entry in OperatorConfig.forges to use for this
    # project. Defaults to "github" for backward compatibility.
    forge: str = "github"
    review_context: str = "general open-source"
    # Prose description of the project's threat model / trust boundaries, fed
    # into security-report triage. Many "vulnerabilities" are really the
    # project's documented stance (e.g. Spark treats submitted code, models,
    # and pipelines as trusted and will run arbitrary code from them). Stating
    # that here lets triage mark such reports as expected behavior instead of
    # flagging them as findings. Empty by default (triage falls back to
    # README/SECURITY.md context only).
    security_model: str = ""
    # Curated CVE-class catalog for the cve-class review check: "spark" for
    # the built-in Apache Spark catalog (grouped from published advisories),
    # a repo-relative or absolute file path for a custom catalog, or empty
    # (the check runs with no classes listed — a misconfiguration the
    # operator should fix). See security/cve_class_catalog.py.
    cve_class_catalog: str = ""
    # Repo-relative path to a threat-model document to load as the security
    # model when ``security_model`` above is not set inline. Empty means
    # auto-discover a conventional threat-model file (e.g.
    # ``.frank/security-model.md``, ``THREAT_MODEL.md``) if one is present in
    # the checked-out repo. SECURITY.md is intentionally not used here — by
    # convention it is a vulnerability-reporting policy, not a trust-boundary
    # statement.
    security_model_file: str = ""
    watched_paths: list[str] = Field(default_factory=list)
    ignore_paths: list[str] = Field(default_factory=list)
    tone: str = "direct"
    test_expectations: str = "tests expected for new features"
    frequent_contributors: list[str] = Field(default_factory=list)
    governance: str = "standard"
    # Free-form prose injected into the reviewer's system prompt: what this
    # project's reviewer actually cares about that isn't captured by the
    # short ``review_context`` label or the ``security_model`` threat
    # boundaries. The place for release-process concerns ("Spark cuts
    # release branches; question the target branch; backport with a sane
    # default"), convention nudges ("new params go after **kwargs"), and
    # review-voice guidance ("prefer deferring out-of-scope concerns to a
    # follow-up JIRA"). Empty by default — the default prompt is enough for
    # a project with no special process.
    review_guidance: str = ""
    # Areas the reviewer should flag for extra consideration when a PR touches
    # them. Each entry is a short descriptor string (``"iceberg/** — Iceberg
    # integration in Spark, flag for extra consideration"``) or a mapping with
    # a ``name`` and matchers (``paths`` / ``keywords`` / ``labels``) — see
    # ``AreaOfInterest``. All of them are injected into the review prompt as a
    # bulleted "flag for extra consideration" list, separate from the free-form
    # ``review_guidance`` prose: guidance is the voice, areas are the watch
    # list. The ones with matchers are also matched without a model
    # (``scoring/areas.py``): scored, shown on the dashboard, pointed out to
    # the reviewer, and — where the entry sets ``auto_review`` — enough on
    # their own to earn the review. Read the prompt text through
    # ``area_descriptors()``. Empty by default.
    review_areas_of_interest: list[AreaOfInterest] = Field(default_factory=list)
    #: Whether Magpie skill text is auto-injected into this project's agent
    #: prompts (review, security review, deep verifier, exploit verifier).
    #: The confinement guard moves the checkout's ``.claude`` aside every run,
    #: so skills reach the agents as prompt text, not installed files. Default
    #: on: a project with no vendored skills gets the same prompt it always did
    #: (the block is empty when nothing matches), so this only ever *adds*
    #: rubric. Set false to opt a project out entirely.
    magpie_skills_enabled: bool = True
    scoring_weights: dict[str, float] = Field(default_factory=dict)
    custom_scoring_expressions: list[str] = Field(default_factory=list)
    custom_scoring_max_boost: int = 30
    watch_keywords: list[str] = Field(default_factory=list)
    collaborator_scores: dict[str, float | None] = Field(default_factory=dict)
    ai_agents: list[str] = Field(default_factory=list)
    #: Forge logins of the project's committers (case-insensitive), by hand.
    #: Usually left empty in favour of ``committer_repos``; the two are
    #: unioned (core.committers.project_committers). Read by triage, merge
    #: readiness, the CI-failure pass and the approved-critical flag, and by
    #: the dashboard, which shows a committer's approval as bold with a
    #: trailing ``*`` (an org member's is bold alone, from the forge's
    #: ``author_association``; see scoring/reviewer_standing.py).
    committers: list[str] = Field(default_factory=list)
    #: ``org/team-slug`` entries (or the team's github.com URL) whose members
    #: are this project's committers — ``apache/spark-committers``. Read once
    #: at worker boot (worker/committers.py) and stored on the Project row.
    #: Needs an org member's token (classic: ``read:org``). The precise
    #: source: repo write access also counts the org's owners.
    committer_teams: list[str] = Field(default_factory=list)
    #: ``owner/repo`` entries whose write-access holders are this project's
    #: committers — ``apache/spark`` itself, or a private repo only committers
    #: can see. Read at boot only when no ``committer_teams`` entry could be
    #: (or none is set). Needs a token with write access to each repo; one the
    #: token cannot read is logged at WARNING and the rest still count.
    committer_repos: list[str] = Field(default_factory=list)
    cve_files: list[str] = Field(default_factory=list)
    #: The PMC this project maps to at the ASF CVE process service
    #: (cveprocess.apache.org) — the ``pmc`` form field when allocating a CVE
    #: and the scope the pasted Bearer tokens are issued for. Empty falls back
    #: to the repo name for ``apache/*`` projects (apache/spark → "spark"),
    #: logged when used; set it when the PMC and the repo name differ.
    cve_process_pmc: str = ""
    #: How this project names its release tags when that is not ``[v]X.Y.Z``:
    #: the part before the version, stripped before the final-release test
    #: (``release-`` for Flink's ``release-1.18.0``, ``rel/`` for a namespaced
    #: ``rel/1.2.3``). Without it, a tag containing ``/`` is not a release of
    #: this project, and a release candidate never is either way. Read by
    #: ``security.release_tags``.
    release_tag_prefix: str = ""
    #: For a scheme no prefix expresses (``STRUTS_7_4_0``, ``REL_5_2_5``): a
    #: regex a final release tag must match in full, case-insensitively. Takes
    #: the place of the version test when set; ``release_tag_prefix`` still
    #: decides which other tags are pre-releases.
    release_tag_pattern: str = ""
    new_contributor_addendum: str = ""
    enabled: bool = True
    # Default review-gating policy (token saver). Controls which PRs the
    # expensive LLM review pipeline runs on *automatically* during a poll:
    #   "all"                   — auto-review every ingested PR (pre-gating
    #                             behavior).
    #   "mentioned_or_authored" — only auto-review PRs the operator authored or
    #                             is personally involved in (requested reviewer,
    #                             assignee, or @-mentioned in the PR body), plus
    #                             those matching a review_areas_of_interest entry
    #                             that sets ``auto_review: true``. The default —
    #                             on high-volume repos (e.g. Spark) this avoids
    #                             burning tokens reviewing every PR.
    #   "triage"                — every PR gets a cheap mergeability triage
    #                             (``mergeability_triage`` in operator.yaml); the
    #                             full review runs on the ones it calls likely
    #                             mergeable or touching review_areas_of_interest,
    #                             and on PRs you're involved in, from
    #                             frequent_contributors/committers, under
    #                             watched_paths, matching an ``auto_review``
    #                             area, or already approved / almost ready.
    #   "none"                  — never auto-review.
    # This gates ONLY the review pipeline: every PR is still ingested, scored,
    # routed, and shown on the dashboard regardless of policy. The dashboard
    # "Force Run Agents" button (force=True) always bypasses the gate. Configs
    # written before this field existed default to "mentioned_or_authored".
    auto_review_policy: str = "mentioned_or_authored"
    # Token-saver mode (off by default). When a project sets this, a PR that
    # passes the auto_review_policy gate still has to earn its full review.
    # Deterministic signals come first, no model call: you are involved
    # (interest_reason — authored/requested/assigned/mentioned), the author is
    # a followed contributor, it touches watched_paths or matches a
    # review_areas_of_interest entry that sets auto_review, or it is already close
    # to merging (merge intent, an almost-ready verdict, at least one approval,
    # or a cached likely-mergeable triage). Anything left goes to one cheap
    # model call (review_worthiness in operator.yaml) that answers Y/N on
    # whether a full review is worth the spend; "unclear" counts as N — the
    # screen exists to cut volume, and every PR stays reviewable on demand via
    # the dashboard's Force Run Agents. Skips are counted in the cycle summary
    # as screen-no / screen-unavailable. Most useful with auto_review_policy:
    # all on a high-volume repo: the policy lets everything through and this
    # flag decides what actually gets reviewed.
    minimize_reviews: bool = False
    # Re-review debounce. ``head_seen_at`` is stamped when the poller first
    # sees a PR's head (open or push), and a review owed on that head waits
    # out a quiet window so a burst of pushes costs one re-review, not one
    # per push. A PR we have never reviewed settles in
    # ``fresh_pr_quiet_minutes`` (a brand-new PR usually gets a follow-up
    # push within minutes); a PR we have reviewed before settles in
    # ``rereview_quiet_minutes``. 0 disables either window and reviews
    # immediately. The window only delays — every owed review still runs on
    # the next cycle after it lapses, and Force Run Agents bypasses it.
    fresh_pr_quiet_minutes: int = 30
    rereview_quiet_minutes: int = 60
    # Poll cost control. A PR whose upstream ``updated_at`` hasn't moved since
    # the last poll — and whose listed title, description, head SHA, labels,
    # reviewers, assignees, and draft state are unchanged — is skipped: no
    # files/detail/comment fetches, no
    # blame git fetches, no downstream review work. Every refreshed PR costs at
    # least three API calls (files, detail, comments), so apache/spark's ~450
    # open PRs came to well over a thousand calls per cycle against a 5000/hour
    # budget. The limit ran dry mid-cycle, ingestion degraded to HTML scrapes,
    # and new PRs stopped landing at all.
    #
    # Some scoring signals age on their own (staleness, "waiting on author"),
    # so an untouched PR is still fully re-processed once this many hours have
    # passed. 0 disables the skip and re-processes everything every cycle.
    # Title, body, and head SHA are part of that comparison: a renamed PR or
    # a new description is written through on the next poll, and a new head
    # SHA is a push.
    poll_refresh_hours: int = 24
    # Re-run reviews after a push only when the PR itself moved within this
    # many days. A year-old open PR that we merely learned a head SHA for is
    # not another agent run. 0 means every push, however old the PR is.
    review_activity_days: int = 30
    # When True (default), WIP/draft PRs are routed to the "wip" queue and
    # skipped by the review pipeline until they graduate (draft flag cleared,
    # title prefix removed). At that point the normal poll cycle re-routes and
    # processes them. Set to false to review drafts immediately.
    skip_wip: bool = True

    # Alert mode — active only when operator-level ``alerts.enabled`` is on.
    alerts: ProjectAlertsConfig = Field(default_factory=ProjectAlertsConfig)

    # v1.5 features
    jira: JiraConfig = Field(default_factory=JiraConfig)
    community_sources: list[CommunitySourceConfig] = Field(default_factory=list)
    downstream: list[DownstreamConfig] = Field(default_factory=list)
    posting: PostingConfig = Field(default_factory=PostingConfig)
    # Scheduled introduced-CVE scan (a per-project daily/weekly/monthly check-in).
    # Off by default; opting a project in sets the cadence. See IntroducedScanConfig.
    introduced_scan: IntroducedScanConfig = Field(default_factory=IntroducedScanConfig)

    # Variant-analysis scan: one agent per confirmed past CVE looking for the
    # same bug pattern elsewhere. Off by default; see VariantScanConfig.
    variant_scan: VariantScanConfig = Field(default_factory=VariantScanConfig)

    # Copy-pasta detection
    copypasta_enabled: bool = False
    copypasta_min_lines: int = 4
    copypasta_scan_extensions: list[str] = Field(default_factory=lambda: [".py"])
    copypasta_llm_enabled: bool = False
    # Noise suppression. Test scaffolding (main guards, license headers, the
    # same six-line harness call in every test file) is duplicated on purpose
    # and telling the author about it is pure noise. A duplicated block that
    # already lives in more than this many *other* files in the repo is an
    # established idiom, not a copy-paste — stay quiet. Set to 0 to disable
    # the ubiquity check and report every match.
    copypasta_max_repo_occurrences: int = 2
    # Extra per-project regexes (matched against whitespace-collapsed lines)
    # that count as boilerplate on top of the built-in set. A block is only
    # reported if it still has copypasta_min_lines of non-boilerplate left.
    copypasta_ignore_patterns: list[str] = Field(default_factory=list)
    # Minimum winnowing (structural, identifier-normalized) overlap ratio for a
    # match between two files in the *same directory* — the lowest bar the tier
    # uses; cross-directory matches are held higher (see copypasta.py
    # _required_overlap). The default suited small projects. On a large,
    # house-styled monorepo (Spark) the structural skeleton of error-class
    # files, config registries, expression nodes and sibling test suites is
    # identical by idiom, so 0.5 structural overlap is just "same language
    # idiom" and the tier ran at ~0% precision. Raise it per project to demand
    # near-verbatim structure before flagging. Range 0.0 to 1.0.
    copypasta_winnow_min_overlap: float = 0.5
    # fnmatch globs for files that copy-paste detection should skip entirely, on
    # BOTH sides of a comparison (the PR's added chunks and the repo files they
    # are matched against). For files that are categorically lists of similar
    # declarations — config registries (``buildConf(...)`` after
    # ``buildConf(...)``), error-class catalogs, deliberately-parallel per-
    # backend test suites — structural overlap is house idiom, not copy-paste
    # worth extracting, and no overlap threshold separates the two. Exclude the
    # file rather than chase the ratio. Example: ``["*SQLConf.scala",
    # "*/internal/config/*.scala"]``.
    copypasta_exclude_paths: list[str] = Field(default_factory=list)

    # Tone Guard — a second LLM pass that rewrites each finding body for
    # constructive tone (``review/tone_guard.py``). On by default, but it earns
    # its keep only when the review model writes harshly. When the review model
    # already produces the operator's voice (the shared COMMENT_VOICE prompt),
    # a second pass over an already-in-voice comment is net-negative on a weaker
    # rewrite model: observed on Spark/gemma dropping leading subjects ("The
    # getent command uses $X" -> "command uses $X"). Turn it off per project to
    # post the review model's own wording unmodified.
    tone_guard_enabled: bool = True

    # Post-check severity calibration: score findings 1-10 and cap to the
    # top-N per check. Combats LLM "everything is critical" inflation (Mantis's
    # /mantis-calibrate). On by default; see CalibrationConfig.
    calibration: CalibrationConfig = Field(default_factory=CalibrationConfig)

    # v1.75 rejection predictor — opt-in. When enabled, drafts are scored
    # with the per-project sklearn model (training it automatically once
    # enough operator actions accumulate) and high-P(rejection) findings are
    # auto-suppressed. Off by default: v1.5+ paths activate only via
    # explicit config.
    rejection_predictor_enabled: bool = False

    # v2 features
    fine_tuned_model: FineTunedModelConfig = Field(default_factory=FineTunedModelConfig)
    merge_queue: MergeQueueConfig = Field(default_factory=MergeQueueConfig)
    # The "Almost Ready to Merge" queue: PRs that probably deserve an LGTM or a
    # merge. On by default (see MergeReadinessConfig).
    merge_readiness: MergeReadinessConfig = Field(default_factory=MergeReadinessConfig)
    # The "CI Failures" queue: classify a red CI run and draft what to tell the
    # author. The automatic pass is opt-in; the buttons are not (see
    # CIFailureConfig).
    ci_failure: CIFailureConfig = Field(default_factory=CIFailureConfig)
    # Test history from a Develocity server as flake evidence for the CI
    # Failures queue and the Branch CI dig. Off unless the project publishes
    # build scans somewhere (see DevelocityConfig).
    develocity: DevelocityConfig = Field(default_factory=DevelocityConfig)
    # The "Fork Setup" queue: PRs whose CI never ran because the author's fork
    # needs a settings change, or whose upstream workflow runs wait for a
    # maintainer's approval (see ForkSetupConfig).
    fork_setup: ForkSetupConfig = Field(default_factory=ForkSetupConfig)
    # CI on the project's own branches (master, the release lines): a red run
    # opens an incident, is dug into, and raises an alert (see BranchCIConfig).
    branch_ci: BranchCIConfig = Field(default_factory=BranchCIConfig)
    # Shepherding pass over the operator's own PRs (draft replies to
    # reviewers, rebase/staleness alerts). v2 — opt-in per project.
    shepherding_enabled: bool = False

    # Re-review rounds: frozen finding refs, a cap on full-finding rounds, and
    # a fixed / declined / open read of earlier findings (see ReviewRoundsConfig).
    review_rounds: ReviewRoundsConfig = Field(default_factory=ReviewRoundsConfig)

    # LLM sub-checks (v1) — e.g. ["coverage"]
    llm_checks: list[str] = Field(default_factory=list)
    api_misuse: APIMisuseConfig = Field(default_factory=APIMisuseConfig)
    backport: BackportConfig = Field(default_factory=BackportConfig)

    # Full-file + first-party-import context for review prompts (v1).
    context: ContextConfig = Field(default_factory=ContextConfig)

    # Recursive Language Model scoring/rejection judges (v1.5, opt-in).
    rlm_scoring: RLMScoringConfig = Field(default_factory=RLMScoringConfig)

    # Differential test runner (§9). Disabled by default; see docs/test-runner.md.
    tests: TestExecutionConfig = Field(default_factory=TestExecutionConfig)

    @field_validator("committer_repos", "committer_teams")
    @classmethod
    def committer_sources_are_pairs(cls, v: list[str], info: ValidationInfo) -> list[str]:
        cleaned: list[str] = []
        for raw in v:
            entry = (raw or "").strip()
            if not entry:
                continue
            # The team page's URL pastes as-is: github.com/orgs/<org>/teams/<slug>.
            team_url = re.match(r"^(?:https?://)?github\.com/orgs/([^/]+)/teams/([^/]+)/?$", entry)
            if team_url and info.field_name == "committer_teams":
                entry = f"{team_url.group(1)}/{team_url.group(2)}"
            entry = entry.strip("/")
            first, _, second = entry.partition("/")
            if not first or not second or "/" in second:
                shape = "org/team-slug" if info.field_name == "committer_teams" else "owner/repo"
                msg = f"{info.field_name} entry {raw!r} is not {shape}"
                raise ValueError(msg)
            cleaned.append(entry)
        return cleaned

    @field_validator("release_tag_pattern")
    @classmethod
    def release_tag_pattern_compiles(cls, v: str) -> str:
        if v:
            try:
                re.compile(v)
            except re.error as exc:
                msg = f"release_tag_pattern is not a valid regex: {exc}"
                raise ValueError(msg) from exc
        return v

    @field_validator("llm_checks")
    @classmethod
    def llm_checks_warn_unknown(cls, v: list[str]) -> list[str]:
        known = {
            "api-misuse",
            "backport",
            "build-wiring",
            "compat",
            "config-docs",
            "concurrency",
            "correctness",
            "coverage",
            "cve-class",
            "design",
            "doc-accuracy",
            "edge-case",
            "error-framework",
            "failure-path",
            "issue-link",
            "malicious-prompt",
            "observability",
            "parity",
            "performance",
            "plan-rules",
            "platform",
            "pr-description",
            "red-team",
            "security",
            "security-context",
            "security-disclosure",
            "simplification",
            "test-pinning",
            "test-runtime",
            "type-semantics",
        }
        for name in v:
            if name not in known:
                logger.warning(
                    "Unknown llm_check '%s'; known checks: %s",
                    name,
                    ", ".join(sorted(known)),
                )
        return v

    @field_validator("auto_review_policy")
    @classmethod
    def auto_review_policy_valid(cls, v: str) -> str:
        v = v.strip().lower()
        known = {"all", "mentioned_or_authored", "triage", "none"}
        if v not in known:
            msg = f"auto_review_policy must be one of {sorted(known)}, got {v!r}"
            raise ValueError(msg)
        return v

    @field_validator("poll_refresh_hours")
    @classmethod
    def poll_refresh_hours_valid(cls, v: int) -> int:
        if v < 0:
            msg = "poll_refresh_hours must be >= 0 (0 re-processes every PR every cycle)"
            raise ValueError(msg)
        return v

    @field_validator("review_activity_days")
    @classmethod
    def review_activity_days_valid(cls, v: int) -> int:
        if v < 0:
            msg = "review_activity_days must be >= 0 (0 re-reviews every push)"
            raise ValueError(msg)
        return v

    @field_validator("fresh_pr_quiet_minutes", "rereview_quiet_minutes")
    @classmethod
    def review_quiet_minutes_valid(cls, v: int) -> int:
        if v < 0:
            msg = "review quiet minutes must be >= 0 (0 disables the settling window)"
            raise ValueError(msg)
        return v

    @field_validator("copypasta_min_lines")
    @classmethod
    def copypasta_min_lines_valid(cls, v: int) -> int:
        if v < 2:
            msg = "copypasta_min_lines must be at least 2"
            raise ValueError(msg)
        return v

    @field_validator("copypasta_scan_extensions")
    @classmethod
    def copypasta_scan_extensions_valid(cls, v: list[str]) -> list[str]:
        # An empty list reads like "scan everything" and silently means the
        # opposite: no chunk matches any extension, so detection is off while
        # copypasta_enabled still says it's on.
        if not v:
            msg = (
                "copypasta_scan_extensions must list at least one extension "
                "(set copypasta_enabled: false to turn the check off)"
            )
            raise ValueError(msg)
        return v

    @field_validator("copypasta_max_repo_occurrences")
    @classmethod
    def copypasta_max_repo_occurrences_valid(cls, v: int) -> int:
        if v < 0:
            msg = "copypasta_max_repo_occurrences must be >= 0 (0 disables the check)"
            raise ValueError(msg)
        return v

    @field_validator("introduced_scan")
    @classmethod
    def introduced_scan_valid(cls, v: IntroducedScanConfig) -> IntroducedScanConfig:
        # A cadence the scheduler doesn't recognise would never fire and look
        # like a silent bug, so normalise and reject at load, not at run time.
        v.cadence = v.cadence.strip().lower()
        if v.cadence not in {"daily", "weekly", "monthly", "month-end"}:
            msg = (
                "introduced_scan.cadence must be one of daily/weekly/monthly/month-end, "
                f"got {v.cadence!r}"
            )
            raise ValueError(msg)
        if v.lookback_days < 1:
            msg = "introduced_scan.lookback_days must be >= 1"
            raise ValueError(msg)
        if v.max_findings < 1:
            msg = "introduced_scan.max_findings must be >= 1"
            raise ValueError(msg)
        if v.timeout_seconds < 60:
            msg = "introduced_scan.timeout_seconds must be >= 60"
            raise ValueError(msg)
        return v

    @field_validator("variant_scan")
    @classmethod
    def variant_scan_valid(cls, v: VariantScanConfig) -> VariantScanConfig:
        v.cadence = v.cadence.strip().lower()
        if v.cadence not in {"daily", "weekly", "monthly"}:
            msg = f"variant_scan.cadence must be one of daily/weekly/monthly, got {v.cadence!r}"
            raise ValueError(msg)
        if v.max_variants_per_cve < 1:
            msg = "variant_scan.max_variants_per_cve must be >= 1"
            raise ValueError(msg)
        if v.max_cves_per_run < 1:
            msg = "variant_scan.max_cves_per_run must be >= 1"
            raise ValueError(msg)
        if v.timeout_seconds < 60:
            msg = "variant_scan.timeout_seconds must be >= 60"
            raise ValueError(msg)
        return v

    @field_validator("copypasta_winnow_min_overlap")
    @classmethod
    def copypasta_winnow_min_overlap_valid(cls, v: float) -> float:
        if not 0.0 <= v <= 1.0:
            msg = "copypasta_winnow_min_overlap must be between 0.0 and 1.0"
            raise ValueError(msg)
        return v

    @field_validator("copypasta_ignore_patterns")
    @classmethod
    def copypasta_ignore_patterns_valid(cls, v: list[str]) -> list[str]:
        # Fail at config load, not halfway through a review cycle.
        for pattern in v:
            try:
                re.compile(pattern)
            except re.error as exc:
                msg = f"copypasta_ignore_patterns entry {pattern!r} is not a valid regex: {exc}"
                raise ValueError(msg) from exc
        return v

    @field_validator("owner", "repo")
    @classmethod
    def name_must_be_valid(cls, v: str) -> str:
        v = v.strip()
        if not v:
            msg = "must not be empty"
            raise ValueError(msg)
        if not GITHUB_NAME_PATTERN.match(v):
            msg = "contains invalid characters"
            raise ValueError(msg)
        return v

    @field_validator("governance")
    @classmethod
    def governance_normalize(cls, v: str) -> str:
        v = v.strip().lower()
        if v not in KNOWN_GOVERNANCE_VALUES:
            logger.warning(
                "Unknown governance value '%s'; known values: %s",
                v,
                ", ".join(sorted(KNOWN_GOVERNANCE_VALUES)),
            )
        return v

    @field_validator("review_areas_of_interest", mode="before")
    @classmethod
    def drop_blank_areas(cls, v: object) -> object:
        # A blank entry was skipped when these were prompt strings; keep that.
        if v is None:
            return []
        if isinstance(v, str):
            v = [v]
        if isinstance(v, (list, tuple)):
            return [
                item
                for item in v
                if item is not None and not (isinstance(item, str) and not item.strip())
            ]
        return v

    @model_validator(mode="after")
    def warn_overlapping_paths(self) -> ProjectConfig:
        overlap = set(self.watched_paths) & set(self.ignore_paths)
        if overlap:
            logger.warning(
                "Project %s has paths in both watched_paths and ignore_paths: %s",
                self.full_name,
                ", ".join(sorted(overlap)),
            )
        return self

    @model_validator(mode="after")
    def warn_duplicate_areas(self) -> ProjectConfig:
        # The name is what a match is known by on the dashboard and in the
        # logs; two areas sharing one cannot be told apart there.
        seen: set[str] = set()
        duplicates: list[str] = []
        for area in self.review_areas_of_interest:
            key = area.name.lower()
            if key in seen and area.name not in duplicates:
                duplicates.append(area.name)
            seen.add(key)
        if duplicates:
            logger.warning(
                "Project %s has more than one review_areas_of_interest entry named %s; "
                "their matches will look like one area. Give each its own name.",
                self.full_name,
                ", ".join(duplicates),
            )
        return self

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.repo}"

    def area_descriptors(self) -> list[str]:
        """Every area of interest as one line of prompt text, in config order."""
        return [area.descriptor for area in self.review_areas_of_interest]

"""Pier agent adapter for ``kimi-cli`` (``MoonshotAI/kimi-cli``, the Python CLI).

Runs the kimi-cli ``kimi`` binary headlessly against DeepSWE (Harbor/Pier)
tasks. Load it via Pier's supported custom-agent entry point — no changes to
Pier itself::

    PYTHONPATH=. pier run -p tasks \\
        --agent-import-path pier_agents.kimi_cli:KimiCli \\
        --model 'moonshotai/Kimi-K2.7-Code' \\
        --ak version=1.39.0 \\
        --env-file /path/to/.env

The adapter mirrors the shape of Pier's built-in ``opencode`` agent (and of
``pier_agents.kimi_code`` in this repo):

* ``install_spec``  – installs a pinned ``kimi-cli`` via ``uv tool install``
  (uv brings its own Python >= 3.12, so no Python is required in the task
  image), inlined into the environment image at build time (where the network
  is unrestricted).
* ``network_allowlist`` – opens only the LLM endpoint host at agent runtime.
* ``run`` – writes ``~/.kimi/config.toml`` (kimi-cli reads credentials from
  there, not from shell env), invokes ``kimi --print -p ...`` in headless
  ``stream-json`` mode (print mode implies ``--yolo`` auto-approval), then
  commits so Pier's ``pre_artifacts.sh`` can capture the work as
  ``git diff <base> HEAD``.

Credentials are read from the runtime environment and written only into the
sandbox's config file; they are never embedded in this module or in Pier logs
at default verbosity.
"""

from __future__ import annotations

import shlex

from pier.agents.installed.base import BaseInstalledAgent, with_prompt_template
from pier.agents.network import allowlist_from_urls
from pier.environments.base import BaseEnvironment
from pier.models.agent.context import AgentContext
from pier.models.agent.install import AgentInstallSpec, InstallStep
from pier.models.agent.network import NetworkAllowlist


class KimiCli(BaseInstalledAgent):
    """Headless ``kimi-cli`` (Python) agent for Pier."""

    # kimi-cli emits stream-json in print mode; the MVP captures it raw and
    # does not yet convert it to Pier's ATIF trajectory format. Grading uses
    # the git patch, so this does not affect scores.
    SUPPORTS_ATIF = False

    _DEFAULT_VERSION = "1.39.0"
    _MODEL_ALIAS = "kimi"  # config.toml [models.<alias>] key we register
    _DEFAULT_MODEL_ID = "moonshotai/Kimi-K2.7-Code"
    _OUTPUT_FILENAME = "kimi.jsonl"

    # ---- identity -------------------------------------------------------
    @staticmethod
    def name() -> str:
        return "kimi-cli"

    def version(self) -> str | None:
        return self._version or self._DEFAULT_VERSION

    # ---- runtime config (read from env; never hardcoded) ----------------
    def _base_url(self) -> str | None:
        return self._get_env("KIMI_BASE_URL") or self._get_env("BASE_URL")

    def _api_key(self) -> str | None:
        return self._get_env("KIMI_API_KEY") or self._get_env("API_KEY")

    def _model_id(self) -> str:
        # `--model` (self.model_name) wins; fall back to $MODEL, then a default.
        return (
            self.model_name
            or self._get_env("KIMI_MODEL")
            or self._get_env("MODEL")
            or self._DEFAULT_MODEL_ID
        )

    # ---- install (inlined into the environment image at BUILD time) -----
    def get_version_command(self) -> str | None:
        return 'export PATH="$HOME/.local/bin:$PATH"; kimi --version'

    def install_spec(self) -> AgentInstallSpec:
        version = self._version or self._DEFAULT_VERSION
        return AgentInstallSpec(
            agent_name=self.name(),
            version=version,
            steps=[
                InstallStep(
                    user="root",
                    env={"DEBIAN_FRONTEND": "noninteractive"},
                    run="apt-get update && apt-get install -y curl git ca-certificates",
                ),
                InstallStep(
                    user="agent",
                    run=(
                        "set -euo pipefail; "
                        "curl -LsSf https://astral.sh/uv/install.sh | sh && "
                        'export PATH="$HOME/.local/bin:$PATH" && '
                        # uv fetches a managed Python >= 3.12 (kimi-cli's
                        # requires-python) when the image doesn't provide one.
                        f"uv tool install kimi-cli=={version} && "
                        "kimi --version"
                    ),
                ),
            ],
            verification_command=self.get_version_command(),
        )

    # ---- runtime network egress (only the LLM endpoint host) ------------
    def network_allowlist(self) -> NetworkAllowlist:
        base_url = self._base_url()
        return allowlist_from_urls([base_url]) if base_url else NetworkAllowlist()

    # ---- run ------------------------------------------------------------
    def _write_config_command(self) -> str:
        """Return a shell command that writes ``~/.kimi/config.toml``.

        kimi-cli does NOT read credentials from shell env — it reads them from
        ``~/.kimi/config.toml``. base_url / api_key / model are passed to this
        exec via the process env (as ``KIMI_CFG_*``), so the secret never
        appears in the command string; the container shell expands them into
        the file.
        """
        alias = self._MODEL_ALIAS
        return (
            'mkdir -p "$HOME/.kimi" && '
            'cat > "$HOME/.kimi/config.toml" <<EOF\n'
            f'default_model = "{alias}"\n'
            "\n"
            "[providers.custom]\n"
            # OpenAI-compatible Chat Completions endpoint. kimi-cli's
            # openai_legacy provider round-trips `reasoning_content` by
            # default, which this endpoint emits.
            'type = "openai_legacy"\n'
            'base_url = "${KIMI_CFG_BASE_URL}"\n'
            'api_key = "${KIMI_CFG_API_KEY}"\n'
            "\n"
            f"[models.{alias}]\n"
            'provider = "custom"\n'
            'model = "${KIMI_CFG_MODEL}"\n'
            "max_context_size = 262144\n"
            "EOF"
        )

    @with_prompt_template
    async def run(
        self,
        instruction: str,
        environment: BaseEnvironment,
        context: AgentContext,
    ) -> None:
        base_url = self._base_url()
        api_key = self._api_key()
        if not base_url or not api_key:
            raise ValueError(
                "kimi-cli adapter requires an endpoint: set BASE_URL/KIMI_BASE_URL "
                "and API_KEY/KIMI_API_KEY (e.g. via `pier run --env-file <.env>`)."
            )

        # Secrets travel via env, not the command string, so they are not
        # embedded in logged commands at default verbosity.
        await self.exec_as_agent(
            environment,
            command=self._write_config_command(),
            env={
                "KIMI_CFG_BASE_URL": base_url,
                "KIMI_CFG_API_KEY": api_key,
                "KIMI_CFG_MODEL": self._model_id(),
            },
        )

        instr = shlex.quote(instruction)
        out = f"/logs/agent/{self._OUTPUT_FILENAME}"
        # Run kimi headless. Print mode implies --yolo (auto-approve). Swallow
        # its exit code so the safety commit below always runs; Pier still runs
        # pre_artifacts.sh even when a step errors, but we want the commit to
        # happen on a non-zero kimi exit too.
        await self.exec_as_agent(
            environment,
            command=(
                'export PATH="$HOME/.local/bin:$PATH"; cd /app || exit 0; '
                f"kimi --print -p {instr} -m {self._MODEL_ALIAS} --output-format stream-json "
                f"</dev/null 2>&1 | stdbuf -oL tee {out}; "
                'rc=${PIPESTATUS[0]}; echo "[kimi-cli] exit code: $rc"; exit 0'
            ),
        )

        # Grading reads `git diff <base> HEAD`; the task prompt already asks the
        # agent to commit, but guarantee nothing is lost on a clean finish.
        await self.exec_as_agent(
            environment,
            command=(
                "cd /app || exit 0; "
                "git config --global --add safe.directory /app >/dev/null 2>&1 || true; "
                "git add -A >/dev/null 2>&1 || true; "
                'git commit -m "kimi-cli agent changes" >/dev/null 2>&1 || true'
            ),
        )

    def populate_context_post_run(self, context: AgentContext) -> None:
        # MVP: raw stream-json is captured to kimi.jsonl for inspection; token
        # accounting / ATIF trajectory parsing is a planned follow-up.
        return None

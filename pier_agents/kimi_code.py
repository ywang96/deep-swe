"""Pier agent adapter for ``@moonshot-ai/kimi-code``.

Runs the kimi-code CLI headlessly against DeepSWE (Harbor/Pier) tasks. Load it
via Pier's supported custom-agent entry point — no changes to Pier itself::

    PYTHONPATH=. pier run -p tasks \\
        --agent-import-path pier_agents.kimi_code:KimiCode \\
        --model 'moonshotai/Kimi-K2.7-Code' \\
        --ak version=0.23.5 \\
        --env-file /path/to/.env

The adapter mirrors the shape of Pier's built-in ``opencode`` agent:

* ``install_spec``  – npm-installs a pinned kimi-code, inlined into the task
  environment image at build time (where the network is unrestricted).
* ``network_allowlist`` – opens only the LLM endpoint host at agent runtime.
* ``run`` – writes ``~/.kimi-code/config.toml`` (kimi-code reads credentials
  from there, not from shell env), invokes ``kimi -p`` in headless
  ``stream-json`` mode, then commits so Pier's ``pre_artifacts.sh`` can capture
  the work as ``git diff <base> HEAD``.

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


class KimiCode(BaseInstalledAgent):
    """Headless ``@moonshot-ai/kimi-code`` agent for Pier."""

    # kimi-code emits stream-json; the MVP captures it raw and does not yet
    # convert it to Pier's ATIF trajectory format. Grading uses the git patch,
    # so this does not affect scores.
    SUPPORTS_ATIF = False

    _DEFAULT_VERSION = "0.23.5"
    _MODEL_ALIAS = "kimi"  # config.toml [models.<alias>] key we register
    _DEFAULT_MODEL_ID = "moonshotai/Kimi-K2.7-Code"
    _OUTPUT_FILENAME = "kimi.jsonl"
    _NODE_VERSION = "22"

    # ---- identity -------------------------------------------------------
    @staticmethod
    def name() -> str:
        return "kimi-code"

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
        return ". ~/.nvm/nvm.sh; kimi --version"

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
                        "curl -o- https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.2/install.sh | bash && "
                        'export NVM_DIR="$HOME/.nvm" && '
                        '\\. "$NVM_DIR/nvm.sh" && '
                        f"nvm install {self._NODE_VERSION} && npm -v && "
                        f"npm i -g @moonshot-ai/kimi-code@{version} && "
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
        """Return a shell command that writes ``~/.kimi-code/config.toml``.

        kimi-code does NOT read credentials from shell env — it reads them from
        ``config.toml``. base_url / api_key / model are passed to this exec via
        the process env (as ``KIMI_CFG_*``), so the secret never appears in the
        command string; the container shell expands them into the file.
        """
        alias = self._MODEL_ALIAS
        return (
            'mkdir -p "$HOME/.kimi-code" && '
            'cat > "$HOME/.kimi-code/config.toml" <<EOF\n'
            f'default_model = "{alias}"\n'
            "\n"
            "[providers.custom]\n"
            'type = "openai"\n'
            'base_url = "${KIMI_CFG_BASE_URL}"\n'
            'api_key = "${KIMI_CFG_API_KEY}"\n'
            "\n"
            f"[models.{alias}]\n"
            'provider = "custom"\n'
            'model = "${KIMI_CFG_MODEL}"\n'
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
                "kimi-code adapter requires an endpoint: set BASE_URL/KIMI_BASE_URL "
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
        # Run kimi headless. Swallow its exit code so the safety commit below
        # always runs; Pier still runs pre_artifacts.sh even when a step errors,
        # but we want the commit to happen on a non-zero kimi exit too.
        await self.exec_as_agent(
            environment,
            command=(
                ". ~/.nvm/nvm.sh; cd /app || exit 0; "
                f"kimi -p {instr} -m {self._MODEL_ALIAS} --output-format stream-json "
                f"</dev/null 2>&1 | stdbuf -oL tee {out}; "
                'rc=${PIPESTATUS[0]}; echo "[kimi-code] exit code: $rc"; exit 0'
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
                'git commit -m "kimi-code agent changes" >/dev/null 2>&1 || true'
            ),
        )

    def populate_context_post_run(self, context: AgentContext) -> None:
        # MVP: raw stream-json is captured to kimi.jsonl for inspection; token
        # accounting / ATIF trajectory parsing is a planned follow-up.
        return None

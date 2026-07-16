# Custom Pier agents for DeepSWE

Pier ships adapters for `claude-code`, `codex`, `opencode`, etc., but not for
Moonshot's kimi agents. This directory adds them through Pier's supported
`--agent-import-path` extension point — **nothing in the `datacurve-pier`
package is modified**, so `uv tool upgrade` won't clobber anything.

## `kimi_code.py` — `@moonshot-ai/kimi-code`

A `BaseInstalledAgent` that installs a pinned kimi-code, runs it headlessly on
each task, and lets Pier grade the resulting commit.

| Concern | How the adapter handles it |
|---|---|
| Install | `npm i -g @moonshot-ai/kimi-code@<version>` (via nvm + Node 22), inlined into the task image at **build** time (network unrestricted there). |
| Headless run | `kimi -p <instruction> -m kimi --output-format stream-json` (no TUI). |
| Credentials | kimi-code reads them from `~/.kimi-code/config.toml`, **not** shell env. The adapter writes that file at run time from `BASE_URL`/`API_KEY` in the environment. |
| Network (air-gapped tasks) | `network_allowlist()` opens **only** the endpoint host derived from `BASE_URL`. |
| Grading | The task prompt tells the agent to commit; the adapter also runs a safety `git add -A && git commit`, so `pre_artifacts.sh` (`git diff <base> HEAD`) always captures the work. |

### Prerequisites

- `datacurve-pier >= 0.3.0` (`uv tool install datacurve-pier`)
- Docker running locally (or use `--env modal`)
- An OpenAI-compatible endpoint reachable **from inside the sandbox**, plus a key
- A `.env` with `BASE_URL`, `API_KEY` (and optionally `MODEL`)

### Run it

Smoke-test one task first (pure CLI, no YAML):

```bash
cd <repo-root>            # so `pier_agents` is importable
PYTHONPATH=. pier run \
  -p tasks \
  --agent-import-path pier_agents.kimi_code:KimiCode \
  --model 'moonshotai/Kimi-K2.7-Code' \
  --ak version=0.23.5 \
  --env-file /path/to/.env \
  -l 1 --sample-seed 0
```

Full 113-task run via the config file:

```bash
PYTHONPATH=. pier run -c kimi-code.yaml --env-file /path/to/.env
```

The API key is read at run time and written only into the sandbox config; it is
never stored in this repo, the adapter, or (at default verbosity) Pier logs.
Inspect a run's raw output at `jobs/<job>/.../agent/kimi.jsonl`, or browse
trajectories with `pier view`.

### Known risks to confirm on the first run

1. **Headless autonomy.** `kimi -p` runs in "auto" permission mode with static
   deny rules. Confirm it actually edits files and runs shell commands
   unattended on a real task; if deny rules are too tight, relax them in the
   generated `config.toml`.
2. **Endpoint reachability.** `BASE_URL`'s host must be routable from inside the
   Docker container and permitted by the allowlist. For an internal-only host,
   verify the local Docker network can reach it.

### MVP scope / follow-ups

- Raw `stream-json` is captured to `kimi.jsonl`; it is **not yet** parsed into
  Pier's ATIF trajectory or token metrics (`populate_context_post_run` is a
  no-op). Grading is unaffected. Parsing is a planned follow-up.
- `kimi-cli` (the separate Python CLI, `MoonshotAI/kimi-cli`) would need its own
  adapter and is **not** included — it has no confirmed non-interactive mode.

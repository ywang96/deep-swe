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

---

## `kimi_cli.py` — `kimi-cli` (`MoonshotAI/kimi-cli`, the Python CLI)

Same shape as `kimi_code.py`, but for the **Python** kimi-cli (version
`1.39.0` by default). Use it with `--agent-import-path
pier_agents.kimi_cli:KimiCli` (see `kimi-cli.yaml` at the repo root).

| Concern | How the adapter handles it |
|---|---|
| Install | `uv tool install kimi-cli==<version>` — uv fetches a managed Python ≥ 3.12 (kimi-cli's `requires-python`), so the task image needs no Python. Inlined at **build** time. |
| Headless run | `kimi --print -p <instruction> -m kimi --output-format stream-json`. Print mode is non-interactive and implies `--yolo` (auto-approve). |
| Credentials | kimi-cli reads them from `~/.kimi/config.toml`, **not** shell env. The adapter writes that file at run time (provider type `openai_legacy`, `max_context_size = 262144`) from `BASE_URL`/`API_KEY` in the environment. |
| Network (air-gapped tasks) | `network_allowlist()` opens **only** the endpoint host derived from `BASE_URL`. |
| Grading | Same as above: safety `git add -A && git commit`, graded via `git diff <base> HEAD`. |

Smoke-test:

```bash
PYTHONPATH=. pier run \
  -p tasks \
  --agent-import-path pier_agents.kimi_cli:KimiCli \
  --model 'moonshotai/Kimi-K2.7-Code' \
  --ak version=1.39.0 \
  --env-file /path/to/.env \
  --job-name smoke-kimi-cli \
  -l 1 --sample-seed 0
```

---

## Prerequisites

1. **`datacurve-pier >= 0.3.0`**
   ```bash
   uv tool install datacurve-pier      # provides the `pier` CLI
   pier --version
   ```
2. **Docker**, running, with permission to build/run containers.
3. **x86_64 host** (see the architecture note below). DeepSWE task images are
   `linux/amd64`.
4. An **OpenAI-compatible endpoint** that is reachable **from inside the
   sandbox**, plus an API key.
5. A **`.env` file** with:
   ```dotenv
   BASE_URL=https://your-endpoint.example/v1
   API_KEY=sk-...
   MODEL=moonshotai/Kimi-K2.7-Code      # optional; --model / model_name wins
   ```

> ⚠️ **Architecture note.** DeepSWE task images are **x86_64**. On an **ARM64
> (`aarch64`) host** the build fails immediately with
> `exec /bin/bash: exec format error` (before the agent even runs). Options on
> ARM:
> - **Run on an x86_64 machine** (recommended), or
> - **Modal**: add `--env modal` (Modal sandboxes are x86_64; requires
>   `modal token set`), or
> - **Local qemu emulation** (slow): `docker run --privileged --rm
>   tonistiigi/binfmt --install amd64`, then run normally.

---

## Run it

Run from the **repo root** so `pier_agents` is importable (`PYTHONPATH=.`).

### 1. Smoke-test a single task (recommended first)

```bash
cd /path/to/deep-swe            # repo root
PYTHONPATH=. pier run \
  -p tasks \
  --agent-import-path pier_agents.kimi_code:KimiCode \
  --model 'moonshotai/Kimi-K2.7-Code' \
  --ak version=0.23.5 \
  --env-file /path/to/.env \
  --job-name smoke-kimi \
  -l 1 --sample-seed 0
```

- `-l 1 --sample-seed 0` — deterministic single-task pick.
- `--ak version=0.23.5` — pins the kimi-code npm version.
- `--env-file` — loads `BASE_URL`/`API_KEY`/`MODEL`; the key is read at run time
  and written only into the sandbox `config.toml` (never committed, and not in
  Pier logs at default verbosity — **do not add `--debug`**, which logs env).

### 2. Full 113-task run (via the config file)

```bash
cd /path/to/deep-swe
PYTHONPATH=. pier run -c kimi-code.yaml --env-file /path/to/.env
```

`kimi-code.yaml` (repo root) pins the adapter, model, and version. Add
`-n <N>` to `pier run` to raise trial concurrency.

### 3. On Modal (parallel x86_64 sandboxes)

```bash
modal token set   # once
PYTHONPATH=. pier run -c kimi-code.yaml --env-file /path/to/.env --env modal
```

The endpoint must be reachable from Modal's network, and its host is opened by
the adapter's `network_allowlist()`.

---

## Inspect results

```
jobs/<job-name>/<task>__<id>/
  ├─ agent/kimi.jsonl        # raw kimi stream-json output (either adapter)
  ├─ artifacts/model.patch   # the graded diff (git diff <base> HEAD)
  ├─ verifier/reward.json     # binary reward + pass fractions
  └─ trial.log                # per-trial log (build + run + verify)
```

Browse trajectories in a UI with `pier view -o jobs`.

---

## Known risks to confirm on the first successful run

1. **Headless autonomy.** kimi-code's `kimi -p` runs in "auto" permission mode
   with static deny rules; kimi-cli's `--print` implies `--yolo`
   (auto-approve). Confirm the agent actually edits files and runs shell
   commands unattended on a real task; for kimi-code, if deny rules are too
   tight, relax them in the generated `config.toml` (see
   `_write_config_command` in `kimi_code.py`).
2. **Endpoint reachability.** `BASE_URL`'s host must be routable from inside the
   sandbox and permitted by the allowlist. For an internal-only host, verify the
   sandbox network can reach it.

## MVP scope / follow-ups

- Both adapters capture raw `stream-json` to `kimi.jsonl`; it is **not yet**
  parsed into Pier's ATIF trajectory or token metrics
  (`populate_context_post_run` is a no-op). Grading is unaffected. Parsing is a
  planned follow-up — note the endpoint is a reasoning model (responses carry
  `reasoning_content`, which kimi-cli's `openai_legacy` provider round-trips
  by default).

## What the ARM64 dry run already confirmed

On an `aarch64` host the build stops at the arch wall, but it first proved the
integration is correct: Pier loaded the adapter via `--agent-import-path`,
inlined this adapter's `install_spec` into the task Dockerfile, and built the
squid egress-proxy that enforces `network_allowlist()`. Remaining validation
(kimi actually editing + committing, and grading) needs an x86_64 run.

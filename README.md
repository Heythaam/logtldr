<p align="center">
  <img src="logo.svg" width="500" alt="logtldr">
</p>

<p align="center">
  <a href="https://github.com/Heythaam/logtldr/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-MIT-green" alt="License"></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-blue" alt="Python 3.10+">
</p>

Pipe noisy logs in, get back what happened, why, and what to check next. Every claim is cited against the original lines — if the AI can't prove it from your logs, it doesn't say it.

```
kubectl logs my-pod --since=1h | logtldr
```

## Install

```bash
pip install logtldr
```

Requires Python 3.10+.

By default logtldr runs locally with [Ollama](https://ollama.com) — no data leaves your machine. To set it up:

```bash
ollama pull llama3.1:8b
```

## Usage

```bash
# Summarize a log file
logtldr /var/log/app/error.log

# Pipe from Docker
docker logs my-container 2>&1 | logtldr

# Pipe from kubectl
kubectl logs deploy/api-server --since=1h | logtldr

# Diagnose a failed CI run
gh run view <run-id> --log-failed | logtldr

# JSON output for scripting
docker logs my-container 2>&1 | logtldr --json | jq '.hypotheses[0].cause'
```

## What You Get

**In your terminal** — a colored, one-screen summary:

```
─────────────────── logtldr ───────────────────
Status: problem_detected
Verdict: Redis hit maxmemory limit, triggering OOM
         and dropping client connections.

Evidence:
  [1] line 42: "OOM command not allowed when used memory > 'maxmemory'"
  [2] line 38: "Client closed connection"

Timeline:
  → line 12: INFO Server started
  → line 38: WARNING Client closed connection
  → line 42: ERROR OOM command not allowed

Check next:
  → Increase maxmemory or add eviction policy
────────────────────────────────────────────────
```

**With `--json`** — structured output you can pipe into `jq`, send to Slack, or feed into other tools.

## Configuration

Save your preferred model and API keys so you don't have to type them every time.

```bash
# Faster but less accurate local model (68% vs 84% in our eval)
logtldr config set-model ollama/qwen2.5:7b

# Or use a cloud model
logtldr config set-model groq/llama-3.3-70b-versatile

# Save an API key (prompts securely, never shown in terminal)
logtldr config set-key groq

# See current config
logtldr config show

# Reset everything
logtldr config clear
```

Config is stored in `~/.config/logtldr/config.json` with restricted permissions.

## CLI Reference

```
logtldr [OPTIONS] [FILE]
```

| Option | Description |
|---|---|
| `FILE` | Log file to analyze. Omit to read from stdin (pipe). |
| `--model NAME` | LLM model to use (overrides saved config). |
| `--local` | Force local mode (Ollama only), even with `--model`. |
| `--json` | Output as JSON instead of colored terminal summary. |
| `--yes` | Confirm sending logs to a cloud API. |
| `--version` | Print version and exit. |
| `config show` | Show saved configuration. |
| `config set-model NAME` | Save a default model. |
| `config set-key PROVIDER` | Save an API key for a provider (groq, openai, anthropic, etc). |
| `config clear` | Delete saved configuration. |

## Using Cloud Models

By default, logtldr uses your local Ollama (`ollama/llama3.1:8b` on `localhost:11434`). To use a cloud model, you need two things:

**1. An API key** — set it as an environment variable or save it:

```bash
# Option A: environment variable
export GROQ_API_KEY=your-key-here

# Option B: save it (more convenient)
logtldr config set-key groq
```

**2. Explicit confirmation** — logtldr never sends logs to an external API without your say-so:

```bash
# Per-command
logtldr --model groq/llama-3.3-70b-versatile --yes app.log

# Or set once for the session
export LOGTLDR_CONFIRM_API=1
```

Without `--yes` or the env var, logtldr prints an error and exits. It never prompts interactively, so piped input never blocks.

Supported providers: `ollama/`, `groq/`, `openai/`, `anthropic/`, `gemini/`, `openrouter/`, `xai/`.

## Privacy & Security

**Local mode is the default.** No flags needed, no data leaves your machine. `--local` and `ollama/` models only accept `localhost` endpoints, and this is tested with all network sockets blocked ([`tests/test_llm_gateway_local.py`](tests/test_llm_gateway_local.py)).

**Works fully offline.** The tokenizer used to fit logs into the model's context ships with the install (via `litellm`), so logtldr never downloads anything at runtime. If it can't be loaded for any reason, logtldr falls back to approximate token counts and says so on stderr.

**Secrets are stripped before anything reaches a model** — local or cloud. The redactor catches:

- API keys and tokens: AWS (`AKIA...`), OpenAI (`sk-...`), GitHub (`ghp_...`, `github_pat_...`), Slack (`xoxb-...`), JWTs, `Bearer` tokens
- Credentials in key/value form: `password=...`, `api_key: ...`, `"token": "..."` (the key name stays visible, only the value is replaced)
- Private key blocks (`-----BEGIN ... PRIVATE KEY-----`), including multi-line ones
- Database URLs, environment variable assignments, IPv4/IPv6 addresses and emails

Each secret becomes a stable placeholder (`ip_1`, `env_var_1`, `secret_kv_1`, …), so the model can still reason about structure without seeing real values. Redaction is tested in CI with every supported format ([`tests/test_redaction_leaks.py`](tests/test_redaction_leaks.py)).

**Tracing is off unless you turn it on.** For debugging cloud runs, logtldr can send traces to [Langfuse](https://langfuse.com). It only does so when you opt in, never in local mode, and it tells you on stderr when it's on:

```bash
pip install "logtldr[tracing]"
export LOGTLDR_TRACING=1     # plus your usual LANGFUSE_* keys
```

Traces contain the redacted prompt and the model's response, never your original log lines.

## How It Works

```
Logs in → parse → redact → template mining (Drain3)
       → anomaly detection → refuse gate
       → LLM → citation validation → rules engine → render
```

The pipeline is designed so the AI proposes and deterministic code verifies:

- **Parse** — auto-detects JSON, plaintext, pytest, Docker, npm, and GitHub Actions formats.
- **Redact** — strips secrets before any LLM call.
- **Template mining** — Drain3 collapses repeated patterns so the model sees structure, not noise.
- **Anomaly detection** — flags new templates, first errors, and frequency spikes.
- **Refuse gate** — healthy logs get "nothing unusual" with no LLM call. Too little data gets "not enough signal." No wasted tokens, no hallucinated problems.
- **LLM** — receives a compressed view under a strict token budget, returns structured JSON validated by Pydantic.
- **Citation check** — every claim must cite an exact log line. If the quote doesn't match, the hypothesis is thrown out.
- **Rules engine** — confidence can only go down, never up. Unknowns come from rules, not the model.

## Benchmarks

Evaluated on 30 hand-labelled cases (Kubernetes, CI/CD, infrastructure), running locally
on a laptop (RTX 2050, 4 GB VRAM). Full details: [bake-off summary](eval/results/bakeoffsummary.md).

| Model | Accuracy | Healthy logs (false positives) | Unknown cases (made-up cause) | Cost |
|---|---|---|---|---|
| `ollama/llama3.1:8b` (default) | **84%** (21/25) | 4/4 (0) | 3/5 (2) | free |
| `ollama/qwen2.5:7b` | 68% (17/25) | 4/4 (0) | 3/5 (2) | free |

- **Accuracy** counts a diagnosis as correct only if it cites the right log lines, with every quote found verbatim in the log. The wording of the explanation itself is not graded.
- **Healthy logs** were never flagged as broken by either model.
- **Known gap:** on 2 of 5 cases built to contain only symptoms (timeouts, retries), both models still suggested a cause. Improving this is the next priority.

## Roadmap

- **Markdown renderer** (`--markdown`) for pasting into Slack / Notion
- **GitHub Action** — run logtldr automatically on failed CI
- **Multi-pod mode** — merge logs from multiple pods before summarizing
- **`--verbose`** — show the full pipeline trace

## Development

```bash
git clone https://github.com/Heythaam/logtldr.git
cd logtldr
pip install -e ".[dev]"
pytest
```

CI runs `pytest`, `ruff`, and `mypy` on every push. See [CONTRIBUTING.md](CONTRIBUTING.md) for the branch and release process.

## License

MIT
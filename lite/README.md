# Decepticon Lite

Run the **Decepticon agent harness** (orchestrator, recon/exploit sub-agents,
69 tools, skills) directly on the host machine — **no Docker, no VM, no tmux**.

This is a thin add-on layer on top of [BitterSecurity/Decepticon](https://github.com/BitterSecurity/Decepticon).
`main` tracks upstream: the only additions live under `lite/` and `.github/`,
so the scheduled sync workflow never conflicts.

## What Lite changes

| Concern | Upstream | Lite |
|---|---|---|
| Sandbox | Kali container + tmux daemon (Docker required) | `local` provider: subprocess on the host, in-process daemon emulation |
| LLM | LiteLLM proxy container | Straight to any OpenAI-compatible server (e.g. a local Basalt/GGUF server) — `CUSTOM_OPENAI_API_*` or `DECEPTICON_LLM__PROXY_URL` |
| Postgres / Neo4j | Compose services | Optional; graph tools degrade gracefully without them |
| C2 / BloodHound / Ghidra / DVWA | Compose services | Not needed for the bare harness |

## Install (Windows, uv)

```powershell
git clone https://github.com/m1nuzz/Decepticon-Lite.git
cd Decepticon-Lite

uv venv --python 3.13 .venv
uv pip install -e packages/decepticon-core -e packages/decepticon -e packages/decepticon-sdk
uv pip install -e lite/decepticon_lite

copy lite\env.lite.example .env   # edit the paths/key to yours
```

## Run a smoke task

```powershell
$env:DECEPTICON_SANDBOX_PROVIDER = "local"
python lite\run_agent.py "Run 'Get-Process | Select -First 3' and report the output."
```

The agents' bash/filesystem tools execute on the host through the `local`
provider; LLM calls go to your OpenAI-compatible endpoint.

## Notes

- Commands run **on your machine** with your user's rights — the container
  isolation upstream provides is gone by design. Point the agents only at
  systems you are authorized to test.
- `DECEPTICON_LITE_SHELL` selects the host shell: `cmd` (default),
  `powershell`, or `bash` (Git Bash on PATH).
- Long commands auto-background after 60 s like the upstream daemon; the
  background-job middleware picks the completion up automatically.
- Scheduled upstream sync lives in `.github/workflows/sync-upstream.yml`
  (daily). Enable GitHub Actions on your fork once for it to run.

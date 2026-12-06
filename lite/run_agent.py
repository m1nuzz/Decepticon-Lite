"""Decepticon Lite runner — one task through the recon agent on the host.

Usage:
    python lite/run_agent.py "task text"
"""

from __future__ import annotations

import os
import sys


def main() -> int:
    task = " ".join(sys.argv[1:]).strip() or "Report the current working directory contents."
    os.environ.setdefault("DECEPTICON_SANDBOX_PROVIDER", "local")

    from decepticon.agents.standard.recon import create_recon_agent

    agent = create_recon_agent()
    final = None
    for chunk in agent.stream(
        {"messages": [{"role": "user", "content": task}]},
        stream_mode="values",
        config={"recursion_limit": 120},
    ):
        messages = chunk.get("messages") or []
        if messages:
            final = messages[-1]
    if final is None:
        print("no output")
        return 1
    content = getattr(final, "content", "")
    if isinstance(content, list):
        content = " ".join(str(part) for part in content)
    print(content)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

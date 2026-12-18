"""
claude_cli.py: one helper for every Claude call the agent makes, via Claude Code on your Pro plan.

    ask(prompt, schema, system_file=..., tools=[...]) → the structured JSON answer

- tools=[] (default) means Claude can only read and answer. Pass e.g. ["WebSearch", "WebFetch"]
  for research, or ["mcp__claude_ai_Gmail__create_draft"] to let it create one Gmail draft.
- The system prompt is passed as a FILE (--system-prompt-file): on Windows `claude` is a .CMD
  script, and .CMD scripts cut off command-line arguments that contain line breaks.
- The prompt goes in through stdin, because long prompts exceed Windows' command-line limit.
"""
import json
import shutil
import subprocess

from agent.browse import load_profile


class ClaudeError(RuntimeError):
    pass


def ask(prompt: str, schema: dict, system_file: str, tools: list[str] | None = None,
        timeout: int = 600) -> tuple[dict, float]:
    tools = tools or []
    builtin = [t for t in tools if not t.startswith("mcp__")]
    cmd = [shutil.which("claude"), "-p",
           "--tools", ",".join(builtin),               # "" = no built-in tools at all
           "--model", load_profile()["llm"]["model"],
           "--system-prompt-file", system_file,
           "--output-format", "json", "--json-schema", json.dumps(schema)]
    if tools:
        cmd += ["--allowedTools", ",".join(tools)]      # pre-approve exactly these, nothing else
    r = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8", timeout=timeout)
    if r.returncode != 0:
        raise ClaudeError(f"claude exited {r.returncode}: {(r.stderr or r.stdout)[:300]}")
    try:
        out = json.loads(r.stdout)
    except json.JSONDecodeError:
        raise ClaudeError(f"not JSON: {r.stdout[:300]}")
    if out.get("is_error") or not out.get("structured_output"):
        raise ClaudeError(f"no structured result: {str(out.get('result'))[:300]}")
    return out["structured_output"], float(out.get("total_cost_usd") or 0)

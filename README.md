# ContextStitch MCP 0.5.0

Keep project decisions across Claude Code sessions. Record a fact with an exact source quotation, detect when that evidence changes, and review proposed replacements before accepting them.

[Architecture](https://contextstitch.tech/whitepaper.html) · [Study](https://contextstitch.tech/study.html) · [Licensing](https://contextstitch.tech/licensing.html)

## Install on Linux or macOS

Use Python 3.11 or newer, Git and Claude Code. Install into a dedicated environment. The server needs no separate model key.

```bash
git clone https://github.com/jabberwoq-archon/contextstitchmcp.git
CS="$HOME/.venvs/contextstitch-mcp"
python3 -m venv "$CS"
"$CS/bin/python" -m pip install ./contextstitchmcp
```

Change into the root of a trusted project, then run the following commands there. Keep the local state directory out of version control.

```bash
CS="$HOME/.venvs/contextstitch-mcp"
"$CS/bin/cs" init
claude mcp add --transport stdio --scope local contextstitch -- "$CS/bin/python" -I -m contextstitch.mcp_server --repo "$PWD"
claude mcp list
```

Start a new Claude Code session. Ask Claude to call `recall` before working, `remember` for a verified fact, and `handoff` with the next task and checks performed. When evidence changes, use `revise`, `review` and `history`. Inspect the proposal in your terminal. Replace 1 with its actual ID and confirm only if the evidence supports the change.

```bash
"$CS/bin/python" -I -m contextstitch.mcp_server --repo "$PWD" --approve 1
```

Use `--reject` instead of `--approve` to decline a proposal.

## Optional Claude Code hooks

MCP registration alone does not enable automatic startup recall. From the project root, print the hook configuration with the following command.

```bash
"$CS/bin/python" -I -m contextstitch.hybrid --repo "$PWD"
```

Review the generated commands and merge the hooks into `.claude/settings.local.json`, preserving existing settings. Restart Claude Code. Use `<retain>Keep the cache TTL at 300 seconds.</retain>` in a prompt to retain an instruction. Retained text is separate from a developer-approved source fact.

## Trust and privacy

Use only in trusted checkouts. The server runs with your account's permissions. Local state in `.contextstitch/` can include excerpts, decisions and session notes. Exclude the whole directory from Git and backups shared with others. Never include credentials. Retrieved content may be sent to your model provider. Terminal confirmation is a workflow control, not an isolation boundary.

## Test the installed package

From this repository's root, run the five offline checks.

```bash
for test in tests/test_*.py; do "$CS/bin/python" -I "$test" || break; done
```

## Terms

Copyright © 2026 Kevin Lackey. Source available under [PolyForm Noncommercial 1.0.0](https://polyformproject.org/licenses/noncommercial/1.0.0). See [LICENSE](LICENSE). For paid client work, business use outside the license permissions, embedding or hosted distribution, [request commercial terms](https://contextstitch.tech/licensing.html). Please submit issues only while contributor terms are pending.

# Streamline

A local Streamlit app that runs a research brief through three CLIs in turn:
Gemini gathers a dossier, Claude writes a draft, Codex edits it and adds an
executive summary. Every stage reads and writes files under `workspace/<job>/`.

## Requirements

- Python 3.10+
- `pip install -r requirements.txt`
- `gemini`, `claude`, and `codex` on `PATH`, each already signed in (OAuth or
  API key). The flags were checked against gemini-cli 0.71.1, Claude Code
  2.1.332, and codex-cli 0.172.0; older versions may lack `--output-format`
  (gemini), `--tools` / `--strict-mcp-config` (claude), or `--ephemeral` (codex)
  and will fail at the first stage that uses them.

## Run

```bash
streamlit run app.py
```

## Notes

- Tool use is disabled at the CLI level only for Claude. Gemini and Codex are
  told not to use tools by their prompts, but their CLIs can still run
  read-only tools (Gemini web search, Codex read-only shell).
- A job is locked while it runs; a second run of the same job is refused.
  Locks left behind by a crashed run expire after about an hour.

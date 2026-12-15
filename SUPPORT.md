# Getting help

caseback is maintained by [Perpetual](https://perpetual.software) on a best-effort basis.

- **Something's broken or looks wrong:** [open a bug report](https://github.com/perpetual-software/caseback/issues/new?template=bug_report.yml).
  Include `caseback --version`, your agent's version (for example `claude --version`), your OS
  and terminal. Agents change their file formats without notice, so the agent's version
  matters most. For anything about jumping or starting sessions, also include `tmux -V` and
  whether caseback was running inside tmux or with `--here`. For `route`, `ask`, `a` or
  `H`, include a redacted command and only the relevant settings. For Teams, include
  the roles and which step failed. Replace prompts, session IDs and paths with examples.
  Keep the team cache, approval requests and result files private.
- **An idea or a question:** [open an issue](https://github.com/perpetual-software/caseback/issues/new/choose).
- **Support for another agent:** see [adding an agent](docs/adding-an-agent.md) and open an
  issue to discuss it.
- **A security problem:** please don't open an issue. Follow [SECURITY.md](SECURITY.md).

Don't paste real prompts, transcripts or file paths you wouldn't want public.
`caseback --demo` is safe to screenshot.

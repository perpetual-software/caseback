# Changelog

All notable changes to caseback are listed here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.1] - 2026-12-08

### Added

- An accessibility statement (`ACCESSIBILITY.md`): what works with screen readers and
  without colour, and what doesn't yet.

### Fixed

- The README's links and demo animation now work on the PyPI project page, not only on
  GitHub.

## [0.1.0] - 2026-12-08

First release.

### Added

- Live terminal view of every running coding-agent session: state, context gauge, activity
  sparkline, last prompt, current action, recap, tool and error counts, edited files and
  token totals.
- Claude Code support.
- Sessions waiting on the user are flagged and sorted first.
- Usage limits in the header. For Claude Code, the 5-hour and weekly plan limits are fed by
  `caseback claude statusline`.
- Agent adapters: one interface (`caseback.agents.base.Agent`) for every agent. Adapters
  can be built in or installed as plugins through the `caseback.agents` entry point.
  `caseback agents` lists them, and `--agent` picks which to watch. A failing adapter is
  reported without stopping the others.
- `check_agent()`, the contract every adapter must pass, for adapter authors.
- `--once` and `--json` snapshots, and a `--demo` mode with made-up sessions.
- Keyboard navigation, a details view, and opening a session's folder.

[Unreleased]: https://github.com/perpetual-software/caseback/compare/v0.1.1...HEAD
[0.1.1]: https://github.com/perpetual-software/caseback/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/perpetual-software/caseback/releases/tag/v0.1.0

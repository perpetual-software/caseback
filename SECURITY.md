# Security policy

## Reporting a vulnerability

Please report security issues privately through GitHub:
[report a vulnerability](https://github.com/perpetual-software/caseback/security/advisories/new).
Don't open a public issue.

We aim to acknowledge a report within three working days and to agree a fix and disclosure
date with you. We'll credit you in the advisory unless you'd rather we didn't.

## Supported versions

Security fixes go into the latest release.

## What's in scope

caseback reads coding agents' local session files and transcripts. Those contain your prompts,
file paths and tool output, so we treat these as security bugs:

- caseback opening, copying or sending anything it shouldn't, for example the `*.key`
  credential files beside Claude Code's session files;
- caseback making any network request;
- text from a transcript reaching the terminal as an escape sequence;
- an agent command, such as `caseback claude statusline`, writing anywhere other than its
  own cache file.

Plugin adapters are ordinary Python packages that you choose to install. They run with your
permissions, so install them only from sources you trust. Bugs in a third-party plugin
belong to that plugin's project.

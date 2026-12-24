<div align="center">

# ApproV

**Open source workflows and approvals, with no database server to run.**

[![Tests](https://github.com/mze3e/approv/actions/workflows/tests.yml/badge.svg)](https://github.com/mze3e/approv/actions/workflows/tests.yml)
[![CodeQL](https://github.com/mze3e/approv/actions/workflows/codeql.yml/badge.svg)](https://github.com/mze3e/approv/actions/workflows/codeql.yml)
[![Docs](https://github.com/mze3e/approv/actions/workflows/docs.yml/badge.svg)](https://mze3e.github.io/approv/)
[![Python](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue)](https://github.com/mze3e/approv/blob/main/pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/mze3e/approv/blob/main/LICENSE)

[Documentation](https://mze3e.github.io/approv/) ·
[Getting started](https://mze3e.github.io/approv/getting-started/) ·
[Write a workflow](https://mze3e.github.io/approv/author-guide/) ·
[Changelog](https://github.com/mze3e/approv/blob/main/CHANGELOG.md)

<img src="https://raw.githubusercontent.com/mze3e/approv/main/docs/images/case.png" alt="A purchase request waiting for a manager's approval" width="800">

</div>

ApproV runs the requests an organisation passes around for approval: purchases,
leave, expenses, supplier onboarding, IT access and whatever you design next. It
is a web page (Streamlit) and an API (FastAPI) started by one command, with its
data kept by [FlashDuck](https://github.com/mze3e/FlashDuck) in a folder and
optionally copied to S3.

## Features

- **Workflows in YAML or a visual Designer**: decisions, parallel approvals, timers, sub-workflows, email and HTTP steps, with versions.
- **An inbox people understand**: claim, reassign, out-of-office cover, due dates and reminders.
- **Sign-in and access control**: Microsoft Entra ID or any OpenID Connect provider, roles per workflow, no self-approval by default.
- **An audit trail** chained by hashes, so changes to it show.
- **Reports and SQL** over your cases, including as of a past date.
- **Optional AI**: draft a workflow from a description, agent steps with human review, questions over your data, and an MCP server for agents.
- **Backups you can test**, restore drills and data retention rules.

## Quick start

With Docker:

```bash
git clone https://github.com/mze3e/approv && cd approv
docker build -t approv .
docker run -p 127.0.0.1:8501:8501 -v approv-data:/data approv
```

Or with Python 3.11 or newer:

```bash
git clone https://github.com/mze3e/approv && cd approv
python -m venv .venv && . .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install .
approv start
```

Open http://localhost:8501 and finish setup with the code printed in the terminal.
Five workflows are ready to try.

## Screenshots

| Inbox | Designer |
|---|---|
| ![Pending approvals](https://raw.githubusercontent.com/mze3e/approv/main/docs/images/inbox.png) | ![Workflow designer](https://raw.githubusercontent.com/mze3e/approv/main/docs/images/designer.png) |

## A workflow

```yaml
format: 2
name: Purchase request
start: {next: request}
steps:
  request: {type: task, assign: starter, actions: {submit: manager}}
  manager:
    type: task
    roles: [APPROVER]
    due: 2wd
    actions:
      approve:
        - {if: "amount <= 1000", to: done}
        - {to: finance}
      reject: stop
  finance: {type: task, roles: [FINANCE], actions: {approve: done, reject: stop}}
  done: {type: end, outcome: approved}
```

## Before you rely on it

ApproV serves plain HTTP: put a proxy that provides HTTPS in front before others
use it. Run one instance per data folder. The tests use stand-ins for Entra ID,
the mail server and the AI model, and emulated S3, so try your own setup of each.
See [security](https://mze3e.github.io/approv/security/).

## Contributing

See [CONTRIBUTING.md](https://github.com/mze3e/approv/blob/main/CONTRIBUTING.md).
Report security problems [privately](https://github.com/mze3e/approv/blob/main/SECURITY.md).

## License

[MIT](https://github.com/mze3e/approv/blob/main/LICENSE) © Ahmed Muzammil

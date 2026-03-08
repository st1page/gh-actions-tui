# gh-actions-tui

A terminal UI for browsing GitHub Actions workflow runs, jobs, and logs.

Built with [textual](https://github.com/Textualize/textual), powered by `gh` CLI.

## Install

```bash
pip install textual
```

Requires [gh CLI](https://cli.github.com/) installed and authenticated.

## Usage

```bash
cd <your-github-repo>
python gh-actions-tui.py
```

## Views

**Runs + Jobs (split pane)** — Left: workflow runs list. Right: jobs for selected run (auto-updates as you navigate).

**Log viewer (full screen)** — Logs grouped by step, with collapsible sections. Failed steps auto-expand.

## Keys

| Key | Runs | Jobs | Log |
|-----|------|------|-----|
| ↑↓ | Select run | Select job | Scroll |
| Enter | Focus jobs | View log | Expand/collapse step |
| Esc | — | Back to runs | Back to jobs |
| r | Refresh | Refresh | — |
| q | Quit | Quit | Quit |

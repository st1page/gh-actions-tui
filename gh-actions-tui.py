#!/usr/bin/env python3
"""GitHub Actions TUI — browse workflow runs, jobs, and logs.

Dependencies:
    pip install textual

Requires:
    - gh CLI (https://cli.github.com/) installed and authenticated
    - Run from within a git repository with a GitHub remote
"""

import json
import subprocess
from datetime import datetime, timezone

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, ScrollableContainer
from textual.widgets import (
    Collapsible,
    DataTable,
    Footer,
    Header,
    LoadingIndicator,
    Static,
)
from textual.coordinate import Coordinate
from textual.screen import Screen
from textual import work
from textual.worker import Worker, WorkerState


# ── Data layer ──────────────────────────────────────────────────────


def _run_gh(*args: str) -> str:
    """Run a gh CLI command and return stdout."""
    result = subprocess.run(
        ["gh", *args],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed: {result.stderr.strip()}")
    return result.stdout


def get_repo_name() -> str:
    data = json.loads(_run_gh("repo", "view", "--json", "nameWithOwner"))
    return data["nameWithOwner"]


def gh_run_list(limit: int = 20) -> list[dict]:
    fields = "databaseId,displayTitle,headBranch,status,conclusion,createdAt,workflowName"
    raw = _run_gh("run", "list", "--json", fields, "--limit", str(limit))
    return json.loads(raw)


def gh_run_jobs(run_id: int) -> list[dict]:
    raw = _run_gh("run", "view", str(run_id), "--json", "jobs")
    data = json.loads(raw)
    return data.get("jobs", [])


def gh_job_log(run_id: int) -> str:
    return _run_gh("run", "view", str(run_id), "--log")


# ── Cache ──────────────────────────────────────────────────────────


class DataCache:
    """Simple in-memory cache for gh CLI results."""

    def __init__(self) -> None:
        self._jobs: dict[int, list[dict]] = {}
        self._logs: dict[int, str] = {}

    def get_jobs(self, run_id: int) -> list[dict] | None:
        return self._jobs.get(run_id)

    def set_jobs(self, run_id: int, jobs: list[dict]) -> None:
        self._jobs[run_id] = jobs

    def get_log(self, run_id: int) -> str | None:
        return self._logs.get(run_id)

    def set_log(self, run_id: int, log: str) -> None:
        self._logs[run_id] = log

    def clear(self) -> None:
        self._jobs.clear()
        self._logs.clear()


_cache = DataCache()


# ── Helpers ─────────────────────────────────────────────────────────

STATUS_ICONS = {
    "completed": {"success": "✓", "failure": "✗", "cancelled": "⊘", "skipped": "⊘"},
    "in_progress": "●",
    "queued": "○",
    "waiting": "○",
    "requested": "○",
    "pending": "○",
}


def status_icon(status: str, conclusion: str | None = None) -> str:
    val = STATUS_ICONS.get(status, "?")
    if isinstance(val, dict):
        return val.get(conclusion or "", "?")
    return val


def relative_time(iso_str: str) -> str:
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        diff = datetime.now(timezone.utc) - dt
        secs = int(diff.total_seconds())
        if secs < 60:
            return "now"
        if secs < 3600:
            return f"{secs // 60}m"
        if secs < 86400:
            return f"{secs // 3600}h"
        return f"{secs // 86400}d"
    except (ValueError, TypeError):
        return "?"


def format_duration(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "-"
    m, s = divmod(int(seconds), 60)
    return f"{m}m {s:02d}s"


def job_duration(job: dict) -> str:
    started = job.get("startedAt")
    completed = job.get("completedAt")
    if not started:
        return "-"
    try:
        t_start = datetime.fromisoformat(started.replace("Z", "+00:00"))
        if completed:
            t_end = datetime.fromisoformat(completed.replace("Z", "+00:00"))
        else:
            t_end = datetime.now(timezone.utc)
        return format_duration((t_end - t_start).total_seconds())
    except (ValueError, TypeError):
        return "-"


# ── Log parsing ─────────────────────────────────────────────────────


def parse_log_steps(raw_log: str, job_name: str) -> list[dict]:
    """Parse gh run view --log output into steps, filtered by job name.

    Lines look like: <job-name>\\t<step-name>\\t<timestamp> <message>
    """
    steps: dict[str, list[str]] = {}
    step_order: list[str] = []
    for line in raw_log.splitlines():
        parts = line.split("\t", 2)
        if len(parts) < 2:
            continue
        line_job = parts[0]
        if line_job != job_name:
            continue
        step_name = parts[1]
        log_line = parts[2] if len(parts) >= 3 else ""
        if step_name not in steps:
            steps[step_name] = []
            step_order.append(step_name)
        steps[step_name].append(log_line)
    return [{"name": name, "lines": steps[name]} for name in step_order]


def _step_looks_failed(lines: list[str]) -> bool:
    """Heuristic: check if a step's log contains failure indicators."""
    fail_markers = ("error", "fail", "FAIL", "Error", "exit code")
    for line in lines[-20:]:  # check last 20 lines
        if any(m in line for m in fail_markers):
            return True
    return False


# ── Screens / Widgets ──────────────────────────────────────────────


class LogScreen(Screen):
    """Full-screen log viewer with collapsible steps."""

    BINDINGS = [
        Binding("escape", "pop_screen", "Back"),
        Binding("q", "quit", "Quit"),
    ]

    CSS = """
    #log-container {
        height: 1fr;
    }
    #log-loading {
        height: 1fr;
        content-align: center middle;
    }
    .step-content {
        padding: 0 0 0 2;
    }
    """

    def __init__(self, run_id: int, job_name: str) -> None:
        super().__init__()
        self.run_id = run_id
        self.job_name = job_name

    def compose(self) -> ComposeResult:
        yield Header()
        yield LoadingIndicator(id="log-loading")
        yield ScrollableContainer(id="log-container")
        yield Footer()

    def on_mount(self) -> None:
        self.title = f"Job: {self.job_name} (#{self.run_id})"
        self.query_one("#log-container").display = False
        self._fetch_log()

    @work(thread=True)
    def _fetch_log(self) -> None:
        """Fetch log in background thread."""
        cached = _cache.get_log(self.run_id)
        if cached is not None:
            raw = cached
        else:
            raw = gh_job_log(self.run_id)
            _cache.set_log(self.run_id, raw)
        steps = parse_log_steps(raw, self.job_name)
        self.app.call_from_thread(self._render_log, steps)

    def _render_log(self, steps: list[dict]) -> None:
        """Render log steps on the main thread."""
        loading = self.query_one("#log-loading", LoadingIndicator)
        container = self.query_one("#log-container")
        loading.display = False
        container.display = True

        if not steps:
            container.mount(Static("[dim]No log output[/dim]"))
            return
        for step in steps:
            failed = _step_looks_failed(step["lines"])
            log_text = "\n".join(step["lines"])
            collapsible = Collapsible(
                Static(log_text, classes="step-content"),
                title=step["name"],
                collapsed=not failed,
            )
            container.mount(collapsible)

    def action_pop_screen(self) -> None:
        self.app.pop_screen()


class GHActionsApp(App):
    """GitHub Actions TUI — browse runs, jobs, and logs."""

    CSS = """
    #main-container {
        height: 1fr;
    }
    #runs-pane {
        width: 1fr;
        border-right: solid $primary;
    }
    #jobs-pane {
        width: 1fr;
    }
    .pane-title {
        dock: top;
        height: 1;
        background: $primary;
        color: $text;
        text-align: center;
        text-style: bold;
    }
    #runs-table, #jobs-table {
        height: 1fr;
    }
    #jobs-header {
        dock: top;
        height: 1;
        background: $surface;
        color: $text-muted;
        padding: 0 1;
    }
    #runs-loading, #jobs-loading {
        height: 1fr;
        content-align: center middle;
    }
    """

    BINDINGS = [
        Binding("q", "quit", "Quit"),
        Binding("r", "refresh", "Refresh"),
        Binding("escape", "focus_runs", "Back to Runs"),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._runs: list[dict] = []
        self._jobs: list[dict] = []
        self._selected_run_id: int | None = None
        self._focus_on_jobs = False
        self._jobs_worker: Worker | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="main-container"):
            with Vertical(id="runs-pane"):
                yield Static("Runs", classes="pane-title")
                yield LoadingIndicator(id="runs-loading")
                yield DataTable(id="runs-table", cursor_type="row")
            with Vertical(id="jobs-pane"):
                yield Static("", id="jobs-header")
                yield LoadingIndicator(id="jobs-loading")
                yield DataTable(id="jobs-table", cursor_type="row")
        yield Footer()

    def on_mount(self) -> None:
        self.query_one("#runs-table").display = False
        self.query_one("#jobs-loading").display = False

        runs_table = self.query_one("#runs-table", DataTable)
        runs_table.add_columns("", " ", "Workflow", "Branch", "Time")

        jobs_table = self.query_one("#jobs-table", DataTable)
        jobs_table.add_columns(" ", "Job", "Duration")

        self._fetch_repo_name()
        self._fetch_runs()

    @work(thread=True)
    def _fetch_repo_name(self) -> None:
        try:
            repo = get_repo_name()
            self.app.call_from_thread(setattr, self, "title", f"gh-actions — {repo}")
        except RuntimeError:
            self.app.call_from_thread(setattr, self, "title", "gh-actions")

    @work(thread=True)
    def _fetch_runs(self) -> None:
        """Fetch runs list in background."""
        try:
            runs = gh_run_list()
        except RuntimeError as e:
            self.app.call_from_thread(self.notify, f"Error: {e}", severity="error")
            self.app.call_from_thread(self._show_runs_table)
            return
        self.app.call_from_thread(self._render_runs, runs)

    def _show_runs_table(self) -> None:
        self.query_one("#runs-loading").display = False
        self.query_one("#runs-table").display = True

    def _render_runs(self, runs: list[dict]) -> None:
        self._runs = runs
        runs_table = self.query_one("#runs-table", DataTable)
        runs_table.clear()
        for run in runs:
            icon = status_icon(run.get("status", ""), run.get("conclusion"))
            runs_table.add_row(
                " ",
                icon,
                run.get("workflowName", "")[:20],
                run.get("headBranch", "")[:15],
                relative_time(run.get("createdAt", "")),
                key=str(run["databaseId"]),
            )
        self._show_runs_table()
        runs_table.focus()
        if runs:
            self._load_jobs_for_run(runs[0]["databaseId"])

    def _update_run_markers(self) -> None:
        """Update the > marker column based on focus state."""
        runs_table = self.query_one("#runs-table", DataTable)
        cursor_row = runs_table.cursor_row
        for i in range(len(self._runs)):
            if self._focus_on_jobs and i == cursor_row:
                marker = "›"
            else:
                marker = " "
            runs_table.update_cell_at(Coordinate(i, 0), marker)

    def _load_jobs_for_run(self, run_id: int) -> None:
        """Start loading jobs for a run (cancels previous in-flight request)."""
        self._selected_run_id = run_id

        # Update header immediately
        run_info = next((r for r in self._runs if r["databaseId"] == run_id), None)
        header = self.query_one("#jobs-header", Static)
        if run_info:
            header.update(
                f"Run #{run_id} · {run_info.get('workflowName', '')} · {run_info.get('headBranch', '')}"
            )

        # Check cache first — render immediately if available
        cached = _cache.get_jobs(run_id)
        if cached is not None:
            self._render_jobs(run_id, cached)
            return

        # Show loading, hide table
        self.query_one("#jobs-loading").display = True
        self.query_one("#jobs-table").display = False

        # Cancel previous worker if still running
        if self._jobs_worker and self._jobs_worker.state == WorkerState.RUNNING:
            self._jobs_worker.cancel()
        self._jobs_worker = self._fetch_jobs(run_id)

    @work(thread=True, exclusive=True, group="jobs")
    def _fetch_jobs(self, run_id: int) -> None:
        """Fetch jobs in background thread."""
        try:
            jobs = gh_run_jobs(run_id)
            _cache.set_jobs(run_id, jobs)
        except RuntimeError as e:
            self.app.call_from_thread(self.notify, f"Error: {e}", severity="error")
            self.app.call_from_thread(self._show_jobs_table)
            return
        # Only render if this run is still selected (user may have moved)
        if self._selected_run_id == run_id:
            self.app.call_from_thread(self._render_jobs, run_id, jobs)

    def _show_jobs_table(self) -> None:
        self.query_one("#jobs-loading").display = False
        self.query_one("#jobs-table").display = True

    def _render_jobs(self, run_id: int, jobs: list[dict]) -> None:
        # Stale check: user may have moved to a different run
        if self._selected_run_id != run_id:
            return
        self._jobs = jobs
        jobs_table = self.query_one("#jobs-table", DataTable)
        jobs_table.clear()
        for job in jobs:
            icon = status_icon(job.get("status", ""), job.get("conclusion"))
            jobs_table.add_row(
                icon,
                job.get("name", "")[:25],
                job_duration(job),
                key=str(job.get("databaseId", "")),
            )
        self._show_jobs_table()

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.data_table.id == "runs-table" and event.row_key:
            try:
                run_id = int(event.row_key.value)
                self._load_jobs_for_run(run_id)
            except (ValueError, TypeError):
                pass

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if event.data_table.id == "runs-table":
            jobs_table = self.query_one("#jobs-table", DataTable)
            if self._jobs:
                self._focus_on_jobs = True
                self._update_run_markers()
                jobs_table.focus()
        elif event.data_table.id == "jobs-table":
            if self._selected_run_id is not None:
                idx = event.cursor_row
                job_name = self._jobs[idx]["name"] if idx < len(self._jobs) else "?"
                self.push_screen(LogScreen(self._selected_run_id, job_name))

    def action_refresh(self) -> None:
        _cache.clear()
        self.query_one("#runs-table").display = False
        self.query_one("#runs-loading").display = True
        self._fetch_runs()
        self.notify("Refreshing...")

    def action_focus_runs(self) -> None:
        self._focus_on_jobs = False
        self._update_run_markers()
        self.query_one("#runs-table", DataTable).focus()


if __name__ == "__main__":
    GHActionsApp().run()

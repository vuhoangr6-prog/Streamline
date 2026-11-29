"""Local research desk. A brief becomes a job folder, then three CLI stages."""

from __future__ import annotations

import json
from pathlib import Path

import streamlit as st

import runner

st.set_page_config(page_title="Research pipeline", layout="wide")

OUTPUTS = (
    ("Brief", "brief.md"),
    ("Gemini dossier", "01_gemini.md"),
    ("Claude draft", "02_claude.md"),
    ("Final report", "report.md"),
)

# A run is queued in session_state and executed on the next rerun, after every
# widget has been drawn disabled. Clicking a widget mid-run would otherwise
# stop the script between stages and silently abandon the pipeline.
PENDING_KEY = "pending_run"
ERROR_KEY = "last_run_error"
busy = PENDING_KEY in st.session_state


def _selected_job() -> Path | None:
    raw = st.session_state.get("job_path")
    if not raw:
        return None
    path = Path(raw)
    return path if path.is_dir() else None


def _load_status(job_dir: Path) -> dict | None:
    status_path = job_dir / "status.json"
    if not status_path.is_file():
        return None
    try:
        return json.loads(status_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _queue_run(job_dir: Path, *, resume: bool) -> None:
    st.session_state[PENDING_KEY] = {"path": str(job_dir), "resume": resume}
    st.session_state.pop(ERROR_KEY, None)
    st.rerun()


def _execute_pending() -> None:
    pending = st.session_state.pop(PENDING_KEY)
    job_dir = Path(pending["path"])
    resume = bool(pending["resume"])
    label = "Resuming pipeline" if resume else "Running pipeline"
    with st.status(label, expanded=True) as status:
        def on_stage(key: str, state: str) -> None:
            status.write(f"{key}: {state}")

        try:
            runner.run_pipeline(job_dir, on_stage=on_stage, resume=resume)
        except runner.PipelineError as exc:
            st.session_state[ERROR_KEY] = {"path": str(job_dir), "message": str(exc)}
            status.update(label="Pipeline failed", state="error")
        else:
            status.update(label="Report written", state="complete")
    # Redraw with fresh stage states and re-enabled widgets.
    st.rerun()


def _escape_math(text: str) -> str:
    # st.markdown treats $...$ as LaTeX, which mangles prices like "$5 to $10".
    return text.replace("$", r"\$")


def _show_logs(job_dir: Path) -> None:
    logs_dir = job_dir / "logs"
    if not logs_dir.is_dir():
        return
    with st.expander("Stage logs"):
        for stage in runner.STAGES:
            stderr_text = runner.read_output(logs_dir, f"{stage.key}.stderr.txt").strip()
            stdout_text = runner.read_output(logs_dir, f"{stage.key}.stdout.txt").strip()
            if not stderr_text and not stdout_text:
                continue
            st.markdown(f"**{stage.title} (`{stage.command}`)**")
            if stderr_text:
                st.code(stderr_text[-4000:], language="text")
            if stdout_text:
                st.caption("stdout")
                st.code(stdout_text[-4000:], language="text")


def _show_job(job_dir: Path) -> None:
    status = _load_status(job_dir)
    title = job_dir.name
    incomplete = False
    if status is not None:
        title = status.get("title") or title
        stages = status.get("stages") or {}
        cols = st.columns(len(runner.STAGES))
        for column, stage in zip(cols, runner.STAGES):
            state = stages.get(stage.key, "pending")
            if state == "done" and not runner.read_output(job_dir, stage.output_name).strip():
                state = "missing output"
            if state != "done":
                incomplete = True
            column.metric(stage.title, state)
        if status.get("error"):
            st.error(status["error"])

    st.subheader(title)
    if incomplete:
        locked = runner.is_locked(job_dir)
        if locked:
            st.caption("This job is running in another session.")
        if st.button(
            "Resume incomplete stages",
            key=f"resume-{job_dir.name}",
            disabled=busy or locked,
        ):
            _queue_run(job_dir, resume=True)

    tabs = st.tabs([label for label, _ in OUTPUTS])
    for tab, (label, name) in zip(tabs, OUTPUTS):
        with tab:
            body = runner.read_output(job_dir, name)
            if body:
                st.markdown(_escape_math(body))
            else:
                st.caption(f"{label} has not been written yet.")
    report = runner.read_output(job_dir, "report.md")
    if report:
        st.download_button(
            "Download report",
            data=report,
            file_name=f"{job_dir.name}.md",
            mime="text/markdown",
            key=f"download-{job_dir.name}",
            disabled=busy,
        )
    _show_logs(job_dir)


st.title("Research pipeline")
st.caption(
    "Gemini structures the brief, Claude writes the draft, and Codex checks consistency and adds the executive summary. Each stage is a file in workspace/."
)

with st.sidebar:
    st.header("Jobs")
    jobs = runner.list_jobs()
    if not jobs:
        st.caption("No jobs yet.")
    else:
        labels = {f"{job.get('title', 'untitled')} · {job.get('id', Path(job['path']).name)}": job["path"] for job in jobs}
        current = st.session_state.get("job_path")
        options = list(labels)
        paths = list(labels.values())
        index = paths.index(current) if current in paths else 0
        choice = st.radio(
            "Saved",
            options,
            index=index,
            label_visibility="collapsed",
            disabled=busy,
        )
        if current in paths:
            if choice != options[index]:
                st.session_state["job_path"] = labels[choice]
        elif not current or not Path(current).is_dir():
            st.session_state["job_path"] = labels[choice]
        # Otherwise the selected job is only momentarily missing from the
        # list (status.json mid-write), so keep it selected.

brief = st.text_area(
    "Research brief",
    height=220,
    placeholder="What should this pipeline examine?",
    disabled=busy,
)
title = st.text_input("Title", placeholder="Short label for the job folder", disabled=busy)
run = st.button("Run pipeline", type="primary", disabled=busy or not brief.strip())

if run:
    try:
        job_dir = runner.create_job(brief, title)
    except runner.PipelineError as exc:
        st.error(str(exc))
    else:
        st.session_state["job_path"] = str(job_dir)
        _queue_run(job_dir, resume=False)

if busy:
    _execute_pending()

selected = _selected_job()
last_error = st.session_state.get(ERROR_KEY)
if last_error and selected is not None and last_error["path"] == str(selected):
    # status.json already shows errors it recorded; this covers ones it could
    # not (e.g. the job was locked by another session).
    status_error = (_load_status(selected) or {}).get("error")
    if status_error != last_error["message"]:
        st.error(last_error["message"])

if selected is not None:
    st.divider()
    _show_job(selected)

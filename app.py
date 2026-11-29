"""Local research desk. A brief becomes a job folder, then three CLI stages."""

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


def _execute_pipeline(job_dir: Path, *, resume: bool = False) -> None:
    label = "Resuming pipeline" if resume else "Running pipeline"
    try:
        with st.status(label, expanded=True) as status:
            def on_stage(key: str, state: str) -> None:
                status.write(f"{key}: {state}")

            runner.run_pipeline(job_dir, on_stage=on_stage, resume=resume)
            status.update(label="Report written", state="complete")
        st.rerun()
    except runner.PipelineError as exc:
        st.error(str(exc))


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
            if state != "done":
                incomplete = True
            column.metric(stage.title, state)
        if status.get("error"):
            st.error(status["error"])

    st.subheader(title)
    if incomplete and st.button("Resume incomplete stages", key=f"resume-{job_dir.name}"):
        _execute_pipeline(job_dir, resume=True)

    tabs = st.tabs([label for label, _ in OUTPUTS])
    for tab, (label, name) in zip(tabs, OUTPUTS):
        with tab:
            body = runner.read_output(job_dir, name)
            if body:
                st.markdown(body)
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
        labels = {f"{job['title']} · {job['id']}": job["path"] for job in jobs}
        current = st.session_state.get("job_path")
        options = list(labels)
        index = 0
        if current in labels.values():
            index = list(labels.values()).index(current)
        choice = st.radio("Saved", options, index=index, label_visibility="collapsed")
        st.session_state["job_path"] = labels[choice]

brief = st.text_area("Research brief", height=220, placeholder="What should this pipeline examine?")
title = st.text_input("Title", placeholder="Short label for the job folder")
run = st.button("Run pipeline", type="primary", disabled=not brief.strip())

if run:
    try:
        job_dir = runner.create_job(brief, title)
        st.session_state["job_path"] = str(job_dir)
    except runner.PipelineError as exc:
        st.error(str(exc))
    else:
        _execute_pipeline(job_dir)

selected = _selected_job()
if selected is not None:
    st.divider()
    _show_job(selected)

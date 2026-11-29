"""File-based research pipeline over the gemini, claude, and codex CLIs.

Each stage reads a system prompt and the previous artifacts from disk, writes a
request file into the job directory, and writes that CLI's markdown reply back
to disk before the next stage starts.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent
PROMPTS = ROOT / "prompts"
WORKSPACE = ROOT / "workspace"

STAGE_TIMEOUT_SECONDS = 20 * 60
LOCK_NAME = ".lock"

StageCallback = Callable[[str, str], None]


class PipelineError(RuntimeError):
    """A stage failed, a CLI is missing, or a job directory is unusable."""


@dataclass(frozen=True)
class Stage:
    key: str
    title: str
    command: str
    prompt_file: Path
    output_name: str
    material_keys: tuple[str, ...]
    # The reply must contain this heading at the start of a line. Anything
    # before it (CLI banners, a stray preamble) is dropped.
    expected_heading: str


STAGES: tuple[Stage, ...] = (
    Stage(
        key="gemini",
        title="Gather",
        command="gemini",
        prompt_file=PROMPTS / "01_gemini.txt",
        output_name="01_gemini.md",
        material_keys=("Research brief",),
        expected_heading="# Research dossier",
    ),
    Stage(
        key="claude",
        title="Draft",
        command="claude",
        prompt_file=PROMPTS / "02_claude.txt",
        output_name="02_claude.md",
        material_keys=("Research brief", "Gemini dossier"),
        expected_heading="# Research draft",
    ),
    Stage(
        key="codex",
        title="Edit",
        command="codex",
        prompt_file=PROMPTS / "03_codex.txt",
        output_name="03_codex.md",
        material_keys=("Research brief", "Gemini dossier", "Claude draft"),
        expected_heading="# ",
    ),
)

# A lock older than every stage timing out back to back belongs to a dead run.
LOCK_STALE_SECONDS = STAGE_TIMEOUT_SECONDS * len(STAGES) + 5 * 60


def create_job(brief: str, title: str | None = None) -> Path:
    """Create a job directory and store the brief as the first artifact."""
    text = brief.strip()
    if not text:
        raise PipelineError("The research brief is empty.")
    label = (title or "untitled").strip() or "untitled"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    base_name = f"{stamp}-{_slug(label)}"
    job_dir = _allocate_job_dir(base_name)
    (job_dir / "logs").mkdir()
    (job_dir / "brief.md").write_text(text + "\n", encoding="utf-8")
    _write_status(
        job_dir,
        {
            "id": job_dir.name,
            "title": label,
            "created": datetime.now(timezone.utc).isoformat(),
            "stages": {stage.key: "pending" for stage in STAGES},
            "error": None,
        },
    )
    return job_dir


def run_pipeline(
    job_dir: Path,
    on_stage: StageCallback | None = None,
    resume: bool = False,
) -> Path:
    """Run every stage in order (or resume from the first incomplete stage)."""
    job_dir = job_dir.resolve()
    if not (job_dir / "brief.md").is_file():
        raise PipelineError(f"No brief.md in {job_dir}.")
    if not (job_dir / "status.json").is_file():
        raise PipelineError(f"No status.json in {job_dir}.")

    _acquire_lock(job_dir)
    try:
        return _run_locked(job_dir, on_stage, resume)
    finally:
        _release_lock(job_dir)


def is_locked(job_dir: Path) -> bool:
    """True while another run holds this job (stale locks do not count)."""
    lock = job_dir / LOCK_NAME
    try:
        age = time.time() - lock.stat().st_mtime
    except OSError:
        return False
    return age < LOCK_STALE_SECONDS


def list_jobs() -> list[dict]:
    """Return saved jobs, newest first."""
    if not WORKSPACE.is_dir():
        return []
    jobs: list[dict] = []
    for path in WORKSPACE.iterdir():
        status_path = path / "status.json"
        if not status_path.is_file():
            continue
        try:
            data = json.loads(status_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        data["path"] = str(path)
        jobs.append(data)
    jobs.sort(key=lambda item: item.get("created", ""), reverse=True)
    return jobs


def read_output(job_dir: Path, name: str) -> str:
    path = job_dir / name
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8", errors="replace")


def _run_locked(job_dir: Path, on_stage: StageCallback | None, resume: bool) -> Path:
    brief_path = job_dir / "brief.md"
    (job_dir / "logs").mkdir(exist_ok=True)
    _set_error(job_dir, None)

    missing_prompts = [str(stage.prompt_file) for stage in STAGES if not stage.prompt_file.is_file()]
    if missing_prompts:
        msg = f"Missing prompt file(s): {', '.join(missing_prompts)}."
        _set_error(job_dir, msg)
        raise PipelineError(msg)

    status = _load_status(job_dir)
    stage_states = status.get("stages") or {}
    stages_to_run: list[Stage] = []
    artifacts: dict[str, str] = {"Research brief": brief_path.read_text(encoding="utf-8")}

    # Once one stage has to run again, every later stage is stale and runs too.
    rerun_rest = False
    for stage in STAGES:
        output_path = job_dir / stage.output_name
        already_done = (
            resume
            and not rerun_rest
            and stage_states.get(stage.key) == "done"
            and output_path.is_file()
            and output_path.read_text(encoding="utf-8").strip() != ""
        )
        if already_done:
            artifacts[_artifact_label(stage.key)] = output_path.read_text(encoding="utf-8")
            _notify(on_stage, stage.key, "done")
        else:
            rerun_rest = True
            stages_to_run.append(stage)

    missing_clis = [stage.command for stage in stages_to_run if shutil.which(stage.command) is None]
    if missing_clis:
        msg = f"Required CLI not on PATH: {', '.join(missing_clis)}."
        _set_error(job_dir, msg)
        raise PipelineError(msg)

    for stage in stages_to_run:
        _notify(on_stage, stage.key, "running")
        _set_stage(job_dir, stage.key, "running")
        try:
            materials = {key: artifacts[key] for key in stage.material_keys}
            packet = _packet(materials)
            # Claude loads the prompt file itself. The other CLIs take one stdin prompt.
            stdin_text = packet if stage.key == "claude" else _compose(
                stage.prompt_file.read_text(encoding="utf-8"), materials
            )
            # Record exactly what the CLI receives on stdin.
            request_path = job_dir / f"{stage.output_name.removesuffix('.md')}_request.md"
            request_path.write_text(stdin_text, encoding="utf-8")
            reply = _run_stage(stage, stdin_text, job_dir)
            (job_dir / stage.output_name).write_text(reply, encoding="utf-8")
        except Exception as exc:
            message = str(exc) if isinstance(exc, PipelineError) else f"{stage.command} failed: {exc!r}"
            _set_stage(job_dir, stage.key, "failed")
            _set_error(job_dir, message)
            _notify(on_stage, stage.key, "failed")
            if isinstance(exc, PipelineError):
                raise
            raise PipelineError(message) from exc
        artifacts[_artifact_label(stage.key)] = reply
        _set_stage(job_dir, stage.key, "done")
        _notify(on_stage, stage.key, "done")

    report_path = job_dir / "report.md"
    report_path.write_text(artifacts["Codex report"], encoding="utf-8")
    return report_path


def _run_stage(stage: Stage, request: str, job_dir: Path) -> str:
    log_dir = job_dir / "logs"
    last_message_path = log_dir / f"{stage.key}.last_message.md"
    if stage.key == "codex" and last_message_path.exists():
        last_message_path.unlink()

    cmd = _command(stage, last_message_path)
    # On Windows, which() resolves gemini.cmd etc.; a bare name would not launch.
    cmd[0] = shutil.which(cmd[0]) or cmd[0]

    try:
        returncode, stdout, stderr, timed_out = _run_process(cmd, request, job_dir)
    except OSError as exc:
        raise PipelineError(f"Failed to launch {stage.command}: {exc}") from exc

    (log_dir / f"{stage.key}.stdout.txt").write_text(stdout, encoding="utf-8")
    (log_dir / f"{stage.key}.stderr.txt").write_text(stderr, encoding="utf-8")
    if timed_out:
        raise PipelineError(f"{stage.command} timed out after {STAGE_TIMEOUT_SECONDS}s.")
    if returncode != 0:
        detail = stderr.strip() or stdout.strip() or "no output"
        tail = detail[-2000:]
        raise PipelineError(f"{stage.command} exited {returncode}: {tail}")

    raw_reply = stdout
    if stage.key == "codex" and last_message_path.is_file():
        file_reply = last_message_path.read_text(encoding="utf-8", errors="replace")
        if file_reply.strip():
            raw_reply = file_reply

    reply = _strip_outer_fence(raw_reply)
    if not reply.strip():
        raise PipelineError(f"{stage.command} returned an empty document.")
    reply = _from_heading(reply, stage.expected_heading)
    if reply is None:
        raise PipelineError(
            f"{stage.command} reply does not contain the heading "
            f"'{stage.expected_heading.strip()}'. See logs/{stage.key}.stdout.txt."
        )
    return reply


def _run_process(cmd: list[str], stdin_text: str, cwd: Path) -> tuple[int, str, str, bool]:
    """Run cmd in its own process group so a timeout kills the whole tree."""
    popen_kwargs: dict = {}
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        cwd=cwd,
        **popen_kwargs,
    )
    try:
        stdout, stderr = proc.communicate(stdin_text, timeout=STAGE_TIMEOUT_SECONDS)
        return proc.returncode, stdout or "", stderr or "", False
    except subprocess.TimeoutExpired:
        _kill_tree(proc)
        try:
            # Popen keeps the partial output and returns it decoded here.
            stdout, stderr = proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:
            stdout, stderr = "", ""
        return proc.returncode if proc.returncode is not None else -1, stdout or "", stderr or "", True


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
            )
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, ProcessLookupError):
        pass
    try:
        proc.kill()
    except OSError:
        pass


def _command(stage: Stage, last_message_path: Path | None = None) -> list[str]:
    if stage.key == "gemini":
        return [
            "gemini",
            "--output-format",
            "text",
            "-p",
            "Follow the piped research instructions exactly. Return only the markdown deliverable.",
        ]
    if stage.key == "claude":
        return [
            "claude",
            "-p",
            "Using only the materials packet on stdin, produce the deliverable required by your system instructions. Return markdown only.",
            "--system-prompt-file",
            str(stage.prompt_file),
            "--output-format",
            "text",
            "--tools",
            "",
            # No --mcp-config is passed, so this loads no MCP servers at all.
            "--strict-mcp-config",
            "--no-session-persistence",
        ]
    if stage.key == "codex":
        cmd = [
            "codex",
            "exec",
            "--skip-git-repo-check",
            "--ephemeral",
            "--sandbox",
            "read-only",
        ]
        if last_message_path is not None:
            cmd.extend(["--output-last-message", str(last_message_path)])
        cmd.append("-")
        return cmd
    raise PipelineError(f"Unknown stage: {stage.key}")


def _packet(materials: dict[str, str]) -> str:
    # Each body sits inside a tag named after its section, so headings inside
    # an artifact (e.g. "## Handoff notes") cannot be mistaken for packet
    # boundaries.
    parts = ["# Materials", ""]
    for label, body in materials.items():
        tag = _tag(label)
        parts.extend([f"## {label}", "", f"<{tag}>", body.strip(), f"</{tag}>", ""])
    return "\n".join(parts).rstrip() + "\n"


def _tag(label: str) -> str:
    return label.lower().replace(" ", "_")


def _compose(instructions: str, materials: dict[str, str]) -> str:
    return instructions.strip() + "\n\n" + _packet(materials)


def _artifact_label(stage_key: str) -> str:
    return {
        "gemini": "Gemini dossier",
        "claude": "Claude draft",
        "codex": "Codex report",
    }[stage_key]


def _strip_outer_fence(text: str) -> str:
    stripped = text.strip()
    lines = stripped.splitlines()
    if len(lines) >= 2 and lines[0].startswith("```") and lines[-1].strip() == "```":
        # Only unwrap when the opening fence stays open until the final line.
        in_fence = True
        for line in lines[1:-1]:
            if line.strip().startswith("```"):
                in_fence = not in_fence
                if not in_fence:
                    break
        else:
            if in_fence:
                stripped = "\n".join(lines[1:-1]).strip()
    return stripped + "\n"


def _from_heading(text: str, heading: str) -> str | None:
    """Return text from the first line starting with heading, or None."""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.startswith(heading):
            return "\n".join(lines[index:]).strip() + "\n"
    return None


def _allocate_job_dir(base_name: str) -> Path:
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    for attempt in range(1, 100):
        name = base_name if attempt == 1 else f"{base_name}-{attempt}"
        candidate = WORKSPACE / name
        try:
            candidate.mkdir(parents=False, exist_ok=False)
            return candidate
        except FileExistsError:
            continue
    raise PipelineError(f"Could not allocate unique directory for {base_name}.")


def _slug(title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    return slug[:40] or "untitled"


def _acquire_lock(job_dir: Path) -> None:
    lock = job_dir / LOCK_NAME
    if lock.exists() and not is_locked(job_dir):
        lock.unlink(missing_ok=True)  # Left behind by a run that died.
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError as exc:
        raise PipelineError("This job is already running in another session.") from exc
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(f"{os.getpid()}\n")


def _release_lock(job_dir: Path) -> None:
    (job_dir / LOCK_NAME).unlink(missing_ok=True)


def _write_status(job_dir: Path, data: dict) -> None:
    # Write then rename, so readers never see a half-written file.
    tmp = job_dir / "status.json.tmp"
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, job_dir / "status.json")


def _load_status(job_dir: Path) -> dict:
    try:
        return json.loads((job_dir / "status.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PipelineError(f"Unreadable status.json in {job_dir}: {exc}") from exc


def _set_stage(job_dir: Path, key: str, state: str) -> None:
    data = _load_status(job_dir)
    data.setdefault("stages", {})[key] = state
    _write_status(job_dir, data)


def _set_error(job_dir: Path, message: str | None) -> None:
    data = _load_status(job_dir)
    data["error"] = message
    _write_status(job_dir, data)


def _notify(callback: StageCallback | None, key: str, state: str) -> None:
    if callback is not None:
        callback(key, state)

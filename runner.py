"""File-based research pipeline over the gemini, claude, and codex CLIs.

Each stage reads a system prompt and the previous artifacts from disk, writes a
request file into the job directory, and writes that CLI's markdown reply back
to disk before the next stage starts.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent
PROMPTS = ROOT / "prompts"
WORKSPACE = ROOT / "workspace"

STAGE_TIMEOUT_SECONDS = 20 * 60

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


STAGES: tuple[Stage, ...] = (
    Stage(
        key="gemini",
        title="Gather",
        command="gemini",
        prompt_file=PROMPTS / "01_gemini.txt",
        output_name="01_gemini.md",
        material_keys=("Research brief",),
    ),
    Stage(
        key="claude",
        title="Draft",
        command="claude",
        prompt_file=PROMPTS / "02_claude.txt",
        output_name="02_claude.md",
        material_keys=("Research brief", "Gemini dossier"),
    ),
    Stage(
        key="codex",
        title="Edit",
        command="codex",
        prompt_file=PROMPTS / "03_codex.txt",
        output_name="03_codex.md",
        material_keys=("Research brief", "Gemini dossier", "Claude draft"),
    ),
)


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
    brief_path = job_dir / "brief.md"
    if not brief_path.is_file():
        raise PipelineError(f"No brief.md in {job_dir}.")
    if not (job_dir / "status.json").is_file():
        raise PipelineError(f"No status.json in {job_dir}.")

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

    for stage in STAGES:
        output_path = job_dir / stage.output_name
        already_done = (
            resume
            and stage_states.get(stage.key) == "done"
            and output_path.is_file()
            and output_path.read_text(encoding="utf-8").strip() != ""
        )
        if already_done:
            artifacts[_artifact_label(stage.key)] = output_path.read_text(encoding="utf-8")
            _notify(on_stage, stage.key, "done")
        else:
            stages_to_run.append(stage)

    missing_clis = [stage.command for stage in stages_to_run if shutil.which(stage.command) is None]
    if missing_clis:
        msg = f"Required CLI not on PATH: {', '.join(missing_clis)}."
        _set_error(job_dir, msg)
        raise PipelineError(msg)

    for stage in stages_to_run:
        _notify(on_stage, stage.key, "running")
        _set_stage(job_dir, stage.key, "running")
        materials = {key: artifacts[key] for key in stage.material_keys}
        packet = _packet(materials)
        request = _compose(stage.prompt_file.read_text(encoding="utf-8"), materials)
        request_path = job_dir / f"{stage.output_name.removesuffix('.md')}_request.md"
        request_path.write_text(request, encoding="utf-8")
        # Claude loads the prompt file itself. The other CLIs take one stdin prompt.
        stdin_text = packet if stage.key == "claude" else request
        try:
            reply = _run_stage(stage, stdin_text, job_dir)
        except PipelineError as exc:
            _set_stage(job_dir, stage.key, "failed")
            _set_error(job_dir, str(exc))
            _notify(on_stage, stage.key, "failed")
            raise
        output_path = job_dir / stage.output_name
        output_path.write_text(reply, encoding="utf-8")
        artifacts[_artifact_label(stage.key)] = reply
        _set_stage(job_dir, stage.key, "done")
        _notify(on_stage, stage.key, "done")

    report_path = job_dir / "report.md"
    report_path.write_text(artifacts["Codex report"], encoding="utf-8")
    return report_path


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
        except json.JSONDecodeError:
            continue
        data["path"] = str(path)
        jobs.append(data)
    jobs.sort(key=lambda item: item.get("created", ""), reverse=True)
    return jobs


def read_output(job_dir: Path, name: str) -> str:
    path = job_dir / name
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8")


def _run_stage(stage: Stage, request: str, job_dir: Path) -> str:
    log_dir = job_dir / "logs"
    last_message_path = log_dir / f"{stage.key}.last_message.md"
    if stage.key == "codex" and last_message_path.exists():
        last_message_path.unlink()

    try:
        completed = subprocess.run(
            _command(stage, last_message_path),
            input=request,
            text=True,
            capture_output=True,
            cwd=job_dir,
            timeout=STAGE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        (log_dir / f"{stage.key}.stdout.txt").write_text(exc.stdout or "", encoding="utf-8")
        (log_dir / f"{stage.key}.stderr.txt").write_text(exc.stderr or "", encoding="utf-8")
        raise PipelineError(
            f"{stage.command} timed out after {STAGE_TIMEOUT_SECONDS}s."
        ) from exc
    except OSError as exc:
        raise PipelineError(f"Failed to launch {stage.command}: {exc}") from exc

    (log_dir / f"{stage.key}.stdout.txt").write_text(completed.stdout, encoding="utf-8")
    (log_dir / f"{stage.key}.stderr.txt").write_text(completed.stderr, encoding="utf-8")
    if completed.returncode != 0:
        detail = completed.stderr.strip() or completed.stdout.strip() or "no output"
        tail = detail[-2000:]
        raise PipelineError(f"{stage.command} exited {completed.returncode}: {tail}")

    raw_reply = completed.stdout
    if stage.key == "codex" and last_message_path.is_file():
        file_reply = last_message_path.read_text(encoding="utf-8")
        if file_reply.strip():
            raw_reply = file_reply

    reply = _strip_outer_fence(raw_reply)
    if not reply.strip():
        raise PipelineError(f"{stage.command} returned an empty document.")
    return reply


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
            "--disallowedTools",
            "mcp__*",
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
    parts = ["# Materials", ""]
    for label, body in materials.items():
        parts.extend([f"## {label}", "", body.strip(), ""])
    return "\n".join(parts).rstrip() + "\n"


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


def _write_status(job_dir: Path, data: dict) -> None:
    (job_dir / "status.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _load_status(job_dir: Path) -> dict:
    return json.loads((job_dir / "status.json").read_text(encoding="utf-8"))


def _set_stage(job_dir: Path, key: str, state: str) -> None:
    data = _load_status(job_dir)
    data["stages"][key] = state
    _write_status(job_dir, data)


def _set_error(job_dir: Path, message: str | None) -> None:
    data = _load_status(job_dir)
    data["error"] = message
    _write_status(job_dir, data)


def _notify(callback: StageCallback | None, key: str, state: str) -> None:
    if callback is not None:
        callback(key, state)

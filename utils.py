import asyncio
import json
import os
import re
import signal
from pathlib import Path

import discord

import config


def safe_folder_name(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", name).strip().strip(".")
    return cleaned[:50] or "unknown"


def fmt_duration(seconds: float) -> str:
    sec = max(0, int(seconds))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d} ({sec / 3600:.1f}시간)"


def fmt_bytes(num: int) -> str:
    units = ["B", "KB", "MB", "GB"]
    val = float(max(0, num))
    for u in units:
        if val < 1024 or u == units[-1]:
            return f"{val:.1f}{u}" if u != "B" else f"{int(val)}B"
        val /= 1024


def bar(ratio: float, width: int = 10) -> str:
    r = max(0.0, min(1.0, ratio))
    filled = int(round(r * width))
    return "█" * filled + "░" * (width - filled)


def dir_size(path: Path) -> int:
    if not path.exists():
        return 0
    total = 0
    for f in path.rglob("*"):
        try:
            if f.is_file():
                total += f.stat().st_size
        except OSError:
            pass
    return total


def render_progress(
    mode: str,
    user_folder: str,
    url: str,
    states: list[tuple[str, str]],
    extra: str = "",
) -> str:
    lines = [f"[{mode}] ({user_folder}): {url}"]
    icon = {"done": "✅", "run": "🔄", "wait": "⏳", "err": "❌"}
    for label, st in states:
        lines.append(f"{icon.get(st, '⏳')} {label}")
    if extra:
        lines.append(extra[:1200])
    return "\n".join(lines)[:1950]


def last_err_line(err: str, default: str = "방송 시작 전 또는 접근 불가") -> str:
    lines = [ln.strip() for ln in err.splitlines() if ln.strip()]
    return re.sub(r"^ERROR:\s*", "", lines[-1])[:140] if lines else default


def terminate_proc(proc: asyncio.subprocess.Process | None):
    if not proc or proc.returncode is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.terminate()
    except ProcessLookupError:
        pass


def terminate_job_procs(job: dict | None):
    if not job:
        return
    for p in list(job.get("procs") or ()):
        terminate_proc(p)


async def sleep_with_cancel(seconds: float) -> bool:
    job = config.active_job
    if job and job.get("cancelled"):
        return True
    ev: asyncio.Event | None = job.get("cancel_event") if job else None
    if not ev:
        await asyncio.sleep(seconds)
        return False
    try:
        await asyncio.wait_for(ev.wait(), timeout=seconds)
        return True
    except asyncio.TimeoutError:
        return bool(job and job.get("cancelled"))


async def run_cmd(*cmd, track_job: bool = False, is_upload: bool = False):
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    job = config.active_job
    if job is not None:
        if is_upload:
            job["upload_proc"] = proc
        elif track_job:
            job["procs"].add(proc)
            if job.get("cancelled"):
                terminate_proc(proc)
    try:
        out, err = await proc.communicate()
    finally:
        if job is not None:
            if is_upload and job.get("upload_proc") is proc:
                job["upload_proc"] = None
            elif track_job:
                job["procs"].discard(proc)
    return proc.returncode, out.decode(errors="ignore").strip(), err.decode(errors="ignore")[-400:]


async def get_gdrive_folder_link(remote_path: str) -> str:
    """공개 권한 변경 없이 Google Drive 폴더 ID를 조회해 링크 문자열로 반환."""
    cleaned = remote_path.rstrip("/")
    if ":" not in cleaned:
        return remote_path

    remote, sub_path = cleaned.split(":", 1)
    if "/" in sub_path:
        parent_sub, target_name = sub_path.rsplit("/", 1)
        parent_path = f"{remote}:{parent_sub}"
    else:
        parent_path = f"{remote}:"
        target_name = sub_path

    code, out, _ = await run_cmd("rclone", "lsjson", "--dirs-only", parent_path)
    if code != 0 or not out:
        return remote_path

    try:
        for item in json.loads(out):
            if item.get("Name") == target_name and item.get("ID"):
                return f"https://drive.google.com/drive/folders/{item['ID']}"
    except json.JSONDecodeError:
        pass
    return remote_path


async def format_save_location(remote_path: str) -> str:
    link = await get_gdrive_folder_link(remote_path)
    if link.startswith("https://"):
        return f"저장 위치: [{remote_path}]({link})"
    return f"저장 위치: {remote_path}"


async def update_status(interaction: discord.Interaction, text: str, state: dict | None = None):
    if not (state and state.get("expired")):
        try:
            await interaction.edit_original_response(content=text)
            return
        except discord.HTTPException:
            if state is not None:
                state["expired"] = True
    try:
        if state is not None and state.get("dm_msg") is not None:
            await state["dm_msg"].edit(content=text)
        else:
            msg = await interaction.user.send(text)
            if state is not None:
                state["dm_msg"] = msg
    except discord.HTTPException:
        print(f"[알림 전송 실패] {text}")

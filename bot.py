import asyncio, os, re, shutil, signal, time
from pathlib import Path
from typing import Literal
import discord
from discord import app_commands

TOKEN = os.environ.get("DISCORD_TOKEN")
if not TOKEN:
    raise SystemExit("DISCORD_TOKEN 환경변수가 없습니다.")

GUILD_ID = os.environ.get("DISCORD_GUILD_ID")
ADMIN_ID = os.environ.get("DISCORD_ADMIN_ID")
REMOTE = "gdrive:video_archive"
BASE_DIR = Path.home() / "downloads"
SEGMENT_SECONDS = 3600
URL_RE = re.compile(
    r'https?://[^\s<>"]*(?:youtube\.com|youtu\.be|sooplive\.co\.kr|sooplive\.com|afreecatv\.com)[^\s<>"]*'
)
YOUTUBE_RE = re.compile(r"(?:youtube\.com|youtu\.be)")
lock = asyncio.Lock()
active_job: dict | None = None

intents = discord.Intents.default()
intents.message_content = True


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


def render_progress(mode: str, user_folder: str, url: str, states: list[tuple[str, str]], extra: str = "") -> str:
    lines = [f"[{mode}] ({user_folder}): {url}"]
    icon = {"done": "✅", "run": "🔄", "wait": "⏳", "err": "❌"}
    for label, st in states:
        lines.append(f"{icon.get(st, '⏳')} {label}")
    if extra:
        lines.append(extra)
    return "\n".join(lines)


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


class Bot(discord.Client):
    def __init__(self):
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        if GUILD_ID:
            guild = discord.Object(id=int(GUILD_ID))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            print(f"길드 명령어 동기화 완료: {GUILD_ID}")
        else:
            await self.tree.sync()
            print("전역 명령어 동기화 완료")


client = Bot()


async def run_cmd(*cmd, track_job: bool = False):
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    job = active_job
    if track_job and job is not None:
        job["proc"] = proc
        if job.get("cancelled"):
            terminate_proc(proc)
    out, err = await proc.communicate()
    if track_job and job is not None and job.get("proc") is proc:
        job["proc"] = None
    return proc.returncode, out.decode(errors="ignore").strip(), err.decode(errors="ignore")[-400:]


async def update_status(interaction: discord.Interaction, text: str):
    try:
        await interaction.edit_original_response(content=text)
    except discord.HTTPException:
        try:
            await interaction.user.send(text)
        except discord.HTTPException:
            print(f"[알림 전송 실패] {text}")


async def get_stream_url(url: str) -> str:
    code, out, _ = await run_cmd("yt-dlp", "-g", "--no-playlist", "-f", "bv*[height<=1080]+ba/b[height<=1080]/b", url)
    if code == 0 and out:
        return out.splitlines()[0].strip()
    return ""


async def upload_completed_segments(seg_dir: Path, remote_dir: str, keep_last: bool):
    files = sorted(seg_dir.glob("part_*.mkv"))
    if not files:
        return 0, ""
    targets = files if keep_last else files[:-1]
    uploaded = 0
    for f in targets:
        code, _, err = await run_cmd("rclone", "move", str(f), f"{remote_dir}/")
        if code != 0:
            return uploaded, err
        uploaded += 1
    return uploaded, ""


async def read_ffmpeg_progress(proc, tracker: dict):
    if not proc.stdout:
        return
    while True:
        line = await proc.stdout.readline()
        if not line:
            break
        text = line.decode(errors="ignore").strip()
        if text.startswith("out_time_ms="):
            try:
                us = int(text.split("=", 1)[1])
                tracker["current_seg_sec"] = max(0.0, us / 1_000_000.0)
            except ValueError:
                pass


async def record_live_segmented(interaction: discord.Interaction, url: str, user_folder: str, remote_dir: str, job_dir: Path):
    seg_dir = job_dir / "segments"
    seg_dir.mkdir(parents=True, exist_ok=True)
    part_idx = 0
    total_uploaded = 0
    uploaded_sec = 0.0
    empty_retries = 0
    last_err = ""
    tracker = {"current_seg_sec": 0.0}

    def states(rec_st="run", fin_st="wait", clean_st="wait"):
        return [("접수", "done"), ("녹화·분할 업로드", rec_st), ("종료·잔여 업로드", fin_st), ("정리", clean_st)]

    while not (active_job and active_job.get("cancelled")):
        stream_url = await get_stream_url(url)
        if not stream_url:
            empty_retries += 1
            if empty_retries >= 4:
                break
            await asyncio.sleep(30)
            continue
        empty_retries = 0

        tracker["current_seg_sec"] = 0.0
        pattern = str(seg_dir / f"part_{part_idx:03d}_%03d.mkv")
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-loglevel", "error",
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "15",
            "-i", stream_url,
            "-c", "copy",
            "-f", "segment",
            "-segment_time", str(SEGMENT_SECONDS),
            "-reset_timestamps", "1",
            "-progress", "pipe:1",
            "-nostats",
            pattern,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        if active_job is not None:
            active_job["proc"] = proc
            if active_job.get("cancelled"):
                terminate_proc(proc)
        prog_task = asyncio.create_task(read_ffmpeg_progress(proc, tracker))

        while proc.returncode is None:
            if active_job and active_job.get("cancelled"):
                terminate_proc(proc)
                break
            try:
                await asyncio.wait_for(proc.wait(), timeout=30)
            except asyncio.TimeoutError:
                up, err = await upload_completed_segments(seg_dir, remote_dir, keep_last=False)
                if up:
                    total_uploaded += up
                    part_idx += up
                    uploaded_sec += up * SEGMENT_SECONDS
                if err:
                    last_err = err
                seg_sec = tracker["current_seg_sec"]
                recorded_sec = uploaded_sec + seg_sec
                seg_ratio = seg_sec / SEGMENT_SECONDS
                local_bytes = dir_size(seg_dir)
                detail = (
                    f"📊 현재 조각: [{bar(seg_ratio)}] {int(seg_ratio * 100)}% ({int(seg_sec // 60)}/{SEGMENT_SECONDS // 60}분)\n"
                    f"⏱️ 누적 녹화: {fmt_duration(recorded_sec)} | 조각: {total_uploaded}개 완료\n"
                    f"💾 로컬 대기: {fmt_bytes(local_bytes)} | 🕒 갱신: {time.strftime('%H:%M:%S')}"
                )
                await update_status(
                    interaction,
                    render_progress("live", user_folder, url, states("run", "wait", "wait"), detail),
                )

        await prog_task
        _, err_bytes = await proc.communicate()
        if active_job is not None and active_job.get("proc") is proc:
            active_job["proc"] = None

        up, err = await upload_completed_segments(seg_dir, remote_dir, keep_last=False)
        total_uploaded += up
        part_idx += up
        uploaded_sec += up * SEGMENT_SECONDS
        if err:
            last_err = err

        if active_job and active_job.get("cancelled"):
            break
        if proc.returncode == 0:
            break
        err_tail = err_bytes.decode(errors="ignore")[-200:]
        if "403" in err_tail or "404" in err_tail or "end of file" in err_tail.lower():
            await asyncio.sleep(15)
        else:
            await asyncio.sleep(20)
            if not any(seg_dir.glob("part_*.mkv")):
                break

    final_sec = uploaded_sec + tracker["current_seg_sec"]
    await update_status(
        interaction,
        render_progress(
            "live",
            user_folder,
            url,
            states("done", "run", "wait"),
            f"⏱️ 누적 녹화: {fmt_duration(final_sec)} | 업로드 완료: {total_uploaded}개",
        ),
    )
    up, err = await upload_completed_segments(seg_dir, remote_dir, keep_last=True)
    total_uploaded += up
    if err:
        last_err = err
    return total_uploaded, final_sec, last_err


@client.event
async def on_ready():
    print(f"로그인 완료: {client.user}")


@client.tree.command(name="cancel", description="현재 진행 중인 다운로드/녹화 작업 취소")
async def cancel(interaction: discord.Interaction):
    job = active_job
    if not job or not lock.locked():
        await interaction.response.send_message("현재 진행 중인 작업이 없습니다.", ephemeral=True)
        return
    is_admin = bool(ADMIN_ID and str(interaction.user.id) == str(ADMIN_ID))
    if interaction.user.id != job["user_id"] and not is_admin:
        await interaction.response.send_message("본인이 시작한 작업만 취소할 수 있습니다.", ephemeral=True)
        return

    job["cancelled"] = True
    terminate_proc(job.get("proc"))
    await interaction.response.send_message("취소 요청을 보냈습니다. 프로세스 종료 및 잔여 조각 정리를 진행합니다.", ephemeral=True)

    ev: asyncio.Event | None = job.get("done_event")
    if ev:
        try:
            await asyncio.wait_for(ev.wait(), timeout=120)
            msg = "취소가 완료되었습니다."
        except asyncio.TimeoutError:
            msg = "정리가 지연되고 있습니다. S7 로그를 확인해 주세요."
    else:
        msg = "취소가 완료되었습니다."

    try:
        await interaction.followup.send(msg, ephemeral=True)
    except discord.HTTPException:
        try:
            await interaction.user.send(msg)
        except discord.HTTPException:
            pass


@client.tree.command(name="moniter", description="유튜브/숲 링크를 받아 Google Drive 사용자별 폴더에 업로드")
@app_commands.describe(
    url="유튜브 또는 숲 링크",
    mode="vod(다시보기) / live(현재부터 1시간 분할) / live_start(유튜브 처음부터 다운로드)",
)
async def moniter(
    interaction: discord.Interaction,
    url: str,
    mode: Literal["vod", "live", "live_start"] = "vod",
):
    global active_job
    m = URL_RE.search(url.strip())
    if not m:
        await interaction.response.send_message("유튜브 또는 숲 링크만 지원합니다.", ephemeral=True)
        return
    target_url = m.group(0)

    if mode == "live_start" and not YOUTUBE_RE.search(target_url):
        await interaction.response.send_message("`live_start` 모드는 유튜브 링크만 지원합니다.", ephemeral=True)
        return

    if lock.locked():
        await interaction.response.send_message("이전 작업 진행 중입니다. `/cancel`로 취소하거나 끝난 뒤 다시 보내주세요.", ephemeral=True)
        return

    user_folder = safe_folder_name(interaction.user.display_name)
    stamp = int(time.time())
    target_remote = f"{REMOTE}/{user_folder}"

    if mode == "live":
        init_states = [("접수", "done"), ("녹화·분할 업로드", "run"), ("종료·잔여 업로드", "wait"), ("정리", "wait")]
        init_extra = "⏱️ 누적 녹화: 00:00:00 (0.0시간)"
    elif mode == "live_start":
        init_states = [("접수", "done"), ("처음부터 다운로드", "run"), ("업로드", "wait"), ("정리", "wait")]
        init_extra = "📦 수신 준비 중..."
    else:
        init_states = [("접수", "done"), ("다운로드", "run"), ("업로드", "wait"), ("정리", "wait")]
        init_extra = ""

    await interaction.response.send_message(
        render_progress(mode, user_folder, target_url, init_states, init_extra),
        ephemeral=True,
    )

    async with lock:
        job_dir = BASE_DIR / str(stamp)
        job_dir.mkdir(parents=True, exist_ok=True)
        done_event = asyncio.Event()
        active_job = {
            "user_id": interaction.user.id,
            "mode": mode,
            "proc": None,
            "cancelled": False,
            "done_event": done_event,
        }
        try:
            if mode == "live":
                remote_dir = f"{target_remote}/live_{stamp}"
                total, sec, err = await record_live_segmented(interaction, target_url, user_folder, remote_dir, job_dir)
                cancelled = bool(active_job and active_job.get("cancelled"))
                note = " (사용자 취소됨)" if cancelled else ""
                final_states = [("접수", "done"), ("녹화·분할 업로드", "done"), ("종료·잔여 업로드", "err" if err else "done"), ("정리", "done")]
                await update_status(
                    interaction,
                    render_progress("live", user_folder, target_url, final_states, f"⏱️ 누적 녹화: {fmt_duration(sec)} | 업로드 {total}개{note}"),
                )
                return

            is_live_start = mode == "live_start"
            dl_label = "처음부터 다운로드" if is_live_start else "다운로드"
            poll_sec = 30 if is_live_start else 15
            cmd = [
                "yt-dlp",
                *(["--live-from-start"] if is_live_start else []),
                "-f", "bv*[height<=1080]+ba/b[height<=1080]/b",
                "-N", "4",
                "--merge-output-format", "mkv" if is_live_start else "mp4",
                "--no-playlist",
                "--no-progress",
                "-o", f"{job_dir}/%(title).50s [%(id)s].%(ext)s",
                target_url,
            ]

            dl_start = time.time()
            dl_task = asyncio.create_task(run_cmd(*cmd, track_job=True))
            while not dl_task.done():
                try:
                    await asyncio.wait_for(asyncio.shield(dl_task), timeout=poll_sec)
                except asyncio.TimeoutError:
                    elapsed = int(time.time() - dl_start)
                    cur_bytes = dir_size(job_dir)
                    if is_live_start:
                        free_bytes = shutil.disk_usage(job_dir).free
                        detail = (
                            f"📦 수신 중: {fmt_bytes(cur_bytes)} | 💾 여유 공간: {fmt_bytes(free_bytes)}\n"
                            f"⏱️ 경과: {fmt_duration(elapsed)} | 🕒 갱신: {time.strftime('%H:%M:%S')}"
                        )
                    else:
                        detail = f"📦 수신 중: {fmt_bytes(cur_bytes)} | ⏱️ 경과: {elapsed // 60}분 {elapsed % 60}초"
                    await update_status(
                        interaction,
                        render_progress(
                            mode,
                            user_folder,
                            target_url,
                            [("접수", "done"), (dl_label, "run"), ("업로드", "wait"), ("정리", "wait")],
                            detail,
                        ),
                    )
            code, _, err = await dl_task

            if active_job and active_job.get("cancelled"):
                await update_status(
                    interaction,
                    render_progress(mode, user_folder, target_url, [("접수", "done"), (dl_label, "err"), ("업로드", "wait"), ("정리", "done")], "사용자 취소됨"),
                )
                return
            if code != 0 or not any(job_dir.iterdir()):
                await update_status(
                    interaction,
                    render_progress(mode, user_folder, target_url, [("접수", "done"), (dl_label, "err"), ("업로드", "wait"), ("정리", "done")], f"```{err or '파일 없음'}```"),
                )
                return

            await update_status(
                interaction,
                render_progress(mode, user_folder, target_url, [("접수", "done"), (dl_label, "done"), ("업로드", "run"), ("정리", "wait")]),
            )
            code, _, err = await run_cmd("rclone", "move", str(job_dir), target_remote)
            if code != 0:
                await update_status(
                    interaction,
                    render_progress(mode, user_folder, target_url, [("접수", "done"), (dl_label, "done"), ("업로드", "err"), ("정리", "wait")], f"```{err}```"),
                )
                return

            await update_status(
                interaction,
                render_progress(mode, user_folder, target_url, [("접수", "done"), (dl_label, "done"), ("업로드", "done"), ("정리", "done")], f"저장 위치: {target_remote}"),
            )
        finally:
            shutil.rmtree(job_dir, ignore_errors=True)
            done_event.set()
            active_job = None


client.run(TOKEN)

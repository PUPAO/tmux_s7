import asyncio
import shutil
import time
from typing import Literal

import discord
from discord import app_commands

import config
from media import extract_dash_pair, get_video_info
from recorder import download_vod, record_live_ffmpeg_fallback, record_live_sq
from utils import (
    fmt_duration,
    format_save_location,
    render_progress,
    safe_folder_name,
    sleep_with_cancel,
    terminate_job_procs,
    terminate_proc,
    update_status,
)


class Bot(discord.Client):
    def __init__(self):
        super().__init__(intents=config.intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        if config.GUILD_ID:
            guild = discord.Object(id=int(config.GUILD_ID))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            print(f"길드 명령어 동기화 완료: {config.GUILD_ID}")
        else:
            await self.tree.sync()
            print("전역 명령어 동기화 완료")


client = Bot()


@client.event
async def on_ready():
    print(f"로그인 완료: {client.user}")


@client.tree.command(name="cancel", description="현재 진행 중인 다운로드/녹화 작업 취소")
async def cancel(interaction: discord.Interaction):
    job = config.active_job
    if not job or not config.lock.locked():
        await interaction.response.send_message("현재 진행 중인 작업이 없습니다.", ephemeral=True)
        return
    is_admin = bool(config.ADMIN_ID and str(interaction.user.id) == str(config.ADMIN_ID))
    if interaction.user.id != job["user_id"] and not is_admin:
        await interaction.response.send_message("본인이 시작한 작업만 취소할 수 있습니다.", ephemeral=True)
        return

    job["cancelled"] = True
    cev: asyncio.Event | None = job.get("cancel_event")
    if cev:
        cev.set()
    terminate_job_procs(job)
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
    mode="vod(다시보기) / live(시작 대기·과거 sq 추격·실시간 1시간 분할 통합)",
)
async def moniter(
    interaction: discord.Interaction,
    url: str,
    mode: Literal["vod", "live"] = "vod",
):
    m = config.URL_RE.search(url.strip())
    if not m:
        await interaction.response.send_message("유튜브 또는 숲 링크만 지원합니다.", ephemeral=True)
        return
    target_url = m.group(0)

    if config.lock.locked():
        await interaction.response.send_message("이전 작업 진행 중입니다. `/cancel`로 취소하거나 끝난 뒤 다시 보내주세요.", ephemeral=True)
        return

    user_folder = safe_folder_name(interaction.user.display_name)
    stamp = int(time.time())
    target_remote = f"{config.REMOTE}/{user_folder}"

    if mode == "live":
        init_states = [
            ("접수", "done"),
            ("시작 대기", "run"),
            ("과거 추격·분할", "wait"),
            ("실시간 유지·분할", "wait"),
            ("종료·잔여 업로드", "wait"),
            ("정리", "wait"),
        ]
        init_extra = "⏳ 방송 상태 확인 중..."
    else:
        init_states = [("접수", "done"), ("다운로드", "run"), ("업로드", "wait"), ("정리", "wait")]
        init_extra = ""

    await interaction.response.send_message(
        render_progress(mode, user_folder, target_url, init_states, init_extra),
        ephemeral=True,
    )

    async with config.lock:
        job_dir = config.BASE_DIR / str(stamp)
        job_dir.mkdir(parents=True, exist_ok=True)
        done_event = asyncio.Event()
        cancel_event = asyncio.Event()
        status_state: dict = {"dm_msg": None, "expired": False}
        config.active_job = {
            "user_id": interaction.user.id,
            "mode": mode,
            "procs": set(),
            "upload_proc": None,
            "cancelled": False,
            "cancel_event": cancel_event,
            "done_event": done_event,
        }
        try:
            if mode == "vod":
                await download_vod(interaction, target_url, user_folder, target_remote, job_dir, status_state)
                return

            remote_dir = f"{target_remote}/live_{stamp}"
            wait_start = time.time()
            wait_tries = 0
            is_yt = bool(config.YOUTUBE_RE.search(target_url))

            while not config.active_job.get("cancelled"):
                info, hint = await get_video_info(target_url, live_from_start=False)
                if config.active_job.get("cancelled"):
                    break

                if info:
                    ls = info.get("live_status")
                    if ls in ("was_live", "not_live", "post_live"):
                        await download_vod(
                            interaction, target_url, user_folder, target_remote, job_dir, status_state,
                            prefix_note="ℹ️ 이미 종료된 방송/일반 영상으로 확인되어 `vod`로 자동 전환합니다.",
                        )
                        return
                    if ls == "is_live" or (ls is None and not is_yt):
                        break
                    hint = "방송 시작 예정 (is_upcoming)" if ls == "is_upcoming" else f"현재 상태: {ls}"

                wait_tries += 1
                waited = time.time() - wait_start
                if waited >= config.MAX_WAIT_SECONDS:
                    await update_status(
                        interaction,
                        render_progress(
                            "live", user_folder, target_url,
                            [("접수", "done"), ("시작 대기", "err"), ("과거 추격·분할", "wait"), ("실시간 유지·분할", "wait"), ("종료·잔여 업로드", "wait"), ("정리", "done")],
                            f"대기 시간 초과 ({config.MAX_WAIT_SECONDS // 3600}시간)",
                        ),
                        status_state,
                    )
                    return

                detail = (
                    f"⏳ 방송 시작 대기 중 (확인 {wait_tries}회 | 경과: {fmt_duration(waited)})\n"
                    f"ℹ️ 상태: {hint}\n"
                    f"🕒 갱신: {time.strftime('%H:%M:%S')} (다음 확인: {config.WAIT_POLL_SECONDS}초 후)"
                )
                await update_status(
                    interaction,
                    render_progress(
                        "live", user_folder, target_url,
                        [("접수", "done"), ("시작 대기", "run"), ("과거 추격·분할", "wait"), ("실시간 유지·분할", "wait"), ("종료·잔여 업로드", "wait"), ("정리", "wait")],
                        detail,
                    ),
                    status_state,
                )
                if await sleep_with_cancel(config.WAIT_POLL_SECONDS):
                    break

            if config.active_job.get("cancelled"):
                await update_status(
                    interaction,
                    render_progress(
                        "live", user_folder, target_url,
                        [("접수", "done"), ("시작 대기", "err"), ("과거 추격·분할", "wait"), ("실시간 유지·분할", "wait"), ("종료·잔여 업로드", "wait"), ("정리", "done")],
                        "시작 대기 중 사용자 취소됨",
                    ),
                    status_state,
                )
                return

            if is_yt:
                if wait_tries > 0:
                    await sleep_with_cancel(3)
                dash_info, _ = await get_video_info(target_url, live_from_start=True)
                pair = extract_dash_pair(dash_info) if dash_info else None
                if pair:
                    status, total, sec, err = await record_live_sq(
                        interaction, target_url, user_folder, remote_dir, job_dir, status_state, pair
                    )
                    if status == "done":
                        cancelled = bool(config.active_job and config.active_job.get("cancelled"))
                        note = " (사용자 취소됨)" if cancelled else ""
                        save_loc = await format_save_location(remote_dir)
                        extra = f"⏱️ 누적 수신: {fmt_duration(sec)} | 업로드 {total}개{note}\n{save_loc}"
                        if err:
                            extra += f"\n```{err}```"
                        await update_status(
                            interaction,
                            render_progress(
                                "live", user_folder, target_url,
                                [("접수", "done"), ("시작 대기", "done"), ("과거 추격·분할", "done"), ("실시간 유지·분할", "done"), ("종료·잔여 업로드", "err" if err else "done"), ("정리", "done")],
                                extra,
                            ),
                            status_state,
                        )
                        return

            fallback_note = "⚠️ DVR/DASH `sq` 미지원 → 현재 시점부터 `ffmpeg` 1시간 분할 녹화로 전환합니다."
            total, sec, err = await record_live_ffmpeg_fallback(
                interaction, target_url, user_folder, remote_dir, job_dir, status_state, wait_done_note=fallback_note
            )
            cancelled = bool(config.active_job and config.active_job.get("cancelled"))
            note = " (사용자 취소됨)" if cancelled else ""
            save_loc = await format_save_location(remote_dir)
            extra = f"⏱️ 누적 녹화: {fmt_duration(sec)} | 업로드 {total}개{note}\n{save_loc}"
            if err:
                extra += f"\n```{err}```"
            await update_status(
                interaction,
                render_progress(
                    "live", user_folder, target_url,
                    [("접수", "done"), ("시작 대기", "done"), ("폴백 분할 녹화", "done"), ("종료·잔여 업로드", "err" if err else "done"), ("정리", "done")],
                    extra,
                ),
                status_state,
            )
        finally:
            terminate_job_procs(config.active_job)
            terminate_proc(config.active_job.get("upload_proc") if config.active_job else None)
            shutil.rmtree(job_dir, ignore_errors=True)
            done_event.set()
            config.active_job = None


client.run(config.TOKEN)

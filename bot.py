import asyncio, os, re, shutil, time
from pathlib import Path
from typing import Literal
import discord
from discord import app_commands

TOKEN = os.environ.get("DISCORD_TOKEN")
if not TOKEN:
    raise SystemExit("DISCORD_TOKEN 환경변수가 없습니다.")

GUILD_ID = os.environ.get("DISCORD_GUILD_ID")  # 선택: 넣으면 즉시 반영
REMOTE = "gdrive:video_archive"
BASE_DIR = Path.home() / "downloads"
URL_RE = re.compile(
    r'https?://[^\s<>"]*(?:youtube\.com|youtu\.be|sooplive\.co\.kr|sooplive\.com|afreecatv\.com)[^\s<>"]*'
)
lock = asyncio.Lock()

intents = discord.Intents.default()
intents.message_content = True


class Bot(discord.Client):
    def __init__(self):
        super().__init__(intents=intents)
        self.tree = app_commands.CommandTree(self)

    async def setup_hook(self):
        if GUILD_ID:
            guild = discord.Object(id=int(GUILD_ID))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            print(f"길드 /moniter 동기화 완료: {GUILD_ID}")
        else:
            await self.tree.sync()
            print("전역 /moniter 동기화 완료 (반영에 최대 1시간 소요 가능)")


client = Bot()


async def run_cmd(*cmd):
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    _, err = await proc.communicate()
    return proc.returncode, err.decode(errors="ignore")[-400:]


async def update_status(interaction: discord.Interaction, text: str):
    try:
        await interaction.edit_original_response(content=text)
    except discord.HTTPException:
        try:
            await interaction.user.send(text)
        except discord.HTTPException:
            print(f"[알림 전송 실패] {text}")


@client.event
async def on_ready():
    print(f"로그인 완료: {client.user}")


@client.event
async def on_message(msg):
    if msg.author.bot:
        return
    if msg.content.strip() == "ping":
        try:
            await msg.author.send("pong")
        except discord.HTTPException:
            pass


@client.tree.command(name="moniter", description="유튜브/숲 링크를 받아 Google Drive에 업로드")
@app_commands.describe(url="유튜브 또는 숲 링크", mode="vod(다시보기) / live(생방송)")
async def moniter(
    interaction: discord.Interaction,
    url: str,
    mode: Literal["vod", "live"] = "vod",
):
    m = URL_RE.search(url.strip())
    if not m:
        await interaction.response.send_message("유튜브 또는 숲 링크만 지원합니다.", ephemeral=True)
        return
    target_url = m.group(0)

    if lock.locked():
        await interaction.response.send_message("이전 작업 진행 중입니다. 끝난 뒤 다시 보내주세요.", ephemeral=True)
        return

    await interaction.response.send_message(
        f"[{mode}] 다운로드 시작: {target_url}",
        ephemeral=True,
    )

    async with lock:
        job_dir = BASE_DIR / str(int(time.time()))
        job_dir.mkdir(parents=True, exist_ok=True)
        try:
            if mode == "live":
                cmd = [
                    "yt-dlp",
                    "-f", "bv*[height<=1080]+ba/b[height<=1080]/b",
                    "--hls-use-mpegts",
                    "--wait-for-video", "30",
                    "--merge-output-format", "mkv",
                    "--no-playlist",
                    "--no-progress",
                    "-o", f"{job_dir}/%(title).50s [%(id)s].%(ext)s",
                    target_url,
                ]
            else:
                cmd = [
                    "yt-dlp",
                    "-f", "bv*[height<=1080]+ba/b[height<=1080]/b",
                    "-N", "4",
                    "--merge-output-format", "mp4",
                    "--no-playlist",
                    "--no-progress",
                    "-o", f"{job_dir}/%(title).50s [%(id)s].%(ext)s",
                    target_url,
                ]

            code, err = await run_cmd(*cmd)
            if code != 0 or not any(job_dir.iterdir()):
                shutil.rmtree(job_dir, ignore_errors=True)
                await update_status(interaction, f"[{mode}] 다운로드 실패:\n```{err or '파일 없음'}```")
                return

            await update_status(interaction, f"[{mode}] Google Drive 업로드 중...")
            code, err = await run_cmd("rclone", "move", str(job_dir), REMOTE)
            if code != 0:
                await update_status(interaction, f"[{mode}] 업로드 실패:\n```{err}```")
                return

            await update_status(interaction, f"[{mode}] 완료 ({REMOTE} 저장·로컬 삭제)")
        finally:
            if job_dir.exists() and not any(job_dir.iterdir()):
                shutil.rmtree(job_dir, ignore_errors=True)


client.run(TOKEN)

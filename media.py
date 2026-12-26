import asyncio
import json
import re
from pathlib import Path

import aiohttp

from utils import last_err_line, run_cmd


async def get_video_info(url: str, live_from_start: bool = False) -> tuple[dict | None, str]:
    cmd = ["yt-dlp", "-J", "--no-playlist", "--no-warnings"]
    if live_from_start:
        cmd.append("--live-from-start")
    cmd.append(url)
    code, out, err = await run_cmd(*cmd, track_job=True)
    if code != 0 or not out:
        return None, last_err_line(err)
    try:
        return json.loads(out), ""
    except json.JSONDecodeError:
        return None, "메타데이터 JSON 파싱 실패"


def extract_dash_pair(info: dict) -> tuple[str, str, dict] | None:
    v_cands = []
    a_cands = []
    for f in info.get("formats") or []:
        cand = ""
        for k in ("fragment_base_url", "url"):
            val = f.get(k) or ""
            if "videoplayback" in val and "manifest/" not in val:
                cand = val
                break
        if not cand:
            continue
        proto = (f.get("protocol") or "").lower()
        vcodec = (f.get("vcodec") or "").lower()
        acodec = (f.get("acodec") or "").lower()
        ext = (f.get("ext") or "").lower()
        height = f.get("height") or 0
        tbr = f.get("tbr") or 0
        abr = f.get("abr") or tbr

        if vcodec not in ("", "none") and acodec in ("", "none") and height <= 1080:
            score = (
                1 if proto.startswith("http_dash") else 0,
                1 if ext == "mp4" else 0,
                1 if "avc" in vcodec else 0,
                height,
                tbr,
            )
            v_cands.append((score, cand, f.get("http_headers") or {}))
        elif acodec not in ("", "none") and vcodec in ("", "none"):
            score = (
                1 if proto.startswith("http_dash") else 0,
                1 if ext == "m4a" or "mp4a" in acodec else 0,
                abr,
            )
            a_cands.append((score, cand))

    if not v_cands or not a_cands:
        return None
    v_cands.sort(key=lambda x: x[0], reverse=True)
    a_cands.sort(key=lambda x: x[0], reverse=True)
    _, v_url, v_headers = v_cands[0]
    _, a_url = a_cands[0]

    headers = {k: v for k, v in (v_headers or info.get("http_headers") or {}).items() if k.lower() != "range"}
    return v_url, a_url, headers


def build_sq_url(base_url: str, sq: int) -> str:
    if re.search(r"([?&])sq=\d+", base_url):
        return re.sub(r"([?&])sq=\d+", rf"\g<1>sq={sq}", base_url, count=1)
    if base_url.endswith(("&sq=", "?sq=")):
        return f"{base_url}{sq}"
    if re.search(r"/sq/\d+", base_url):
        return re.sub(r"/sq/\d+", f"/sq/{sq}", base_url, count=1)
    if base_url.endswith("/sq/"):
        return f"{base_url}{sq}"
    sep = "&" if "?" in base_url else "?"
    return f"{base_url}{sep}sq={sq}"


def strip_sq_url(base_url: str) -> str:
    u = re.sub(r"([?&])sq=\d*", r"\1", base_url)
    return u.replace("?&", "?").replace("&&", "&").rstrip("?&")


def parse_head_headers(headers) -> tuple[int, int]:
    head_seq = -1
    head_ms = 0
    if headers.get("X-Head-Seqnum"):
        try:
            head_seq = int(headers["X-Head-Seqnum"])
        except ValueError:
            pass
    if headers.get("X-Head-Time-Millis"):
        try:
            head_ms = int(headers["X-Head-Time-Millis"])
        except ValueError:
            pass
    elif headers.get("X-Head-Time-Sec"):
        try:
            head_ms = int(float(headers["X-Head-Time-Sec"]) * 1000)
        except ValueError:
            pass
    return head_seq, head_ms


async def probe_seq(session: aiohttp.ClientSession, url: str) -> tuple[int, int, int]:
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=12, connect=8)) as resp:
            hs, hm = parse_head_headers(resp.headers)
            status = resp.status
            resp.close()
            return status, hs, hm
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return 0, -1, 0


async def find_start_seq(
    session: aiohttp.ClientSession,
    v_base: str,
    a_base: str,
) -> tuple[int, int, int] | None:
    st0, head_seq, head_ms = await probe_seq(session, build_sq_url(v_base, 0))
    if head_seq < 0:
        _, head_seq, hm2 = await probe_seq(session, strip_sq_url(v_base))
        if hm2 > 0:
            head_ms = hm2

    if st0 == 200 and head_seq >= 0:
        ast, _, _ = await probe_seq(session, build_sq_url(a_base, 0))
        if ast == 200:
            return 0, head_seq, head_ms
        return None

    if head_seq < 0:
        return None

    hi = max(0, head_seq - 1)
    st_hi = 0
    for off in range(1, 6):
        cand = max(0, head_seq - off)
        st_c, hs_c, hm_c = await probe_seq(session, build_sq_url(v_base, cand))
        if hs_c >= 0:
            head_seq = hs_c
        if hm_c > 0:
            head_ms = hm_c
        if st_c == 200:
            hi = cand
            st_hi = 200
            break
    if st_hi != 200:
        return None

    lo = 0
    ans = hi
    while lo <= hi:
        mid = (lo + hi) // 2
        st_m, hs_m, hm_m = await probe_seq(session, build_sq_url(v_base, mid))
        if hs_m >= 0:
            head_seq = hs_m
        if hm_m > 0:
            head_ms = hm_m
        if st_m == 200:
            ans = mid
            hi = mid - 1
        elif st_m in (404, 410):
            lo = mid + 1
        else:
            return None

    if head_seq > 30 and (head_seq - ans) <= 5:
        return None

    ast, _, _ = await probe_seq(session, build_sq_url(a_base, ans))
    if ast != 200:
        ast2, _, _ = await probe_seq(session, build_sq_url(a_base, min(ans + 1, head_seq)))
        if ast2 != 200:
            return None

    return ans, head_seq, head_ms


async def probe_seg_duration(path: Path) -> float | None:
    code, out, _ = await run_cmd(
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path),
        track_job=True,
    )
    if code == 0 and out:
        try:
            d = float(out.splitlines()[0].strip())
            if 0.2 <= d <= 30.0:
                return d
        except ValueError:
            pass
    return None


async def fetch_bytes(session: aiohttp.ClientSession, url: str) -> tuple[int, bytes, int, int]:
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=25, connect=10)) as resp:
            hs, hm = parse_head_headers(resp.headers)
            if resp.status != 200:
                resp.close()
                return resp.status, b"", hs, hm
            data = await resp.read()
            return 200, data, hs, hm
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return 0, b"", -1, 0


async def fetch_pair(session: aiohttp.ClientSession, v_base: str, a_base: str, sq: int):
    v_res, a_res = await asyncio.gather(
        fetch_bytes(session, build_sq_url(v_base, sq)),
        fetch_bytes(session, build_sq_url(a_base, sq)),
    )
    return sq, v_res, a_res


async def mux_chunk(v_path: Path, a_path: Path, out_path: Path) -> tuple[bool, str]:
    code, _, err = await run_cmd(
        "ffmpeg", "-y", "-loglevel", "error",
        "-i", str(v_path), "-i", str(a_path),
        "-map", "0:v:0", "-map", "1:a:0",
        "-c", "copy",
        str(out_path),
        track_job=True,
    )
    if code == 0 and out_path.exists() and out_path.stat().st_size > 0:
        return True, ""
    code, _, err2 = await run_cmd(
        "ffmpeg", "-y", "-loglevel", "error",
        "-fflags", "+genpts",
        "-i", str(v_path), "-i", str(a_path),
        "-map", "0:v:0", "-map", "1:a:0",
        "-c", "copy",
        str(out_path),
        track_job=True,
    )
    if code == 0 and out_path.exists() and out_path.stat().st_size > 0:
        return True, ""
    return False, err2 or err


async def get_stream_url(url: str) -> tuple[str, str]:
    code, out, err = await run_cmd(
        "yt-dlp", "-g", "--no-playlist",
        "-f", "bv*[height<=1080]+ba/b[height<=1080]/b",
        url,
        track_job=True,
    )
    if code == 0 and out:
        return out.splitlines()[0].strip(), ""
    return "", last_err_line(err)


async def upload_completed_segments(seg_dir: Path, remote_dir: str, keep_last: bool):
    files = sorted(seg_dir.glob("part_*.mkv"))
    if not files:
        return 0, ""
    targets = files if keep_last else files[:-1]
    uploaded = 0
    for f in targets:
        code, _, err = await run_cmd("rclone", "move", str(f), f"{remote_dir}/", is_upload=True)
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
                tracker["current_run_sec"] = max(0.0, us / 1_000_000.0)
            except ValueError:
                pass

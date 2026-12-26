import asyncio
import shutil
import time
from pathlib import Path

import aiohttp
import discord

import config
from media import (
    extract_dash_pair,
    fetch_pair,
    find_start_seq,
    get_stream_url,
    get_video_info,
    mux_chunk,
    probe_seg_duration,
    read_ffmpeg_progress,
    upload_completed_segments,
)
from utils import (
    bar,
    dir_size,
    fmt_bytes,
    fmt_duration,
    format_save_location,
    render_progress,
    run_cmd,
    sleep_with_cancel,
    terminate_proc,
    update_status,
)


async def record_live_ffmpeg_fallback(
    interaction: discord.Interaction,
    url: str,
    user_folder: str,
    remote_dir: str,
    job_dir: Path,
    status_state: dict,
    wait_done_note: str = "",
):
    seg_dir = job_dir / "segments"
    seg_dir.mkdir(parents=True, exist_ok=True)
    run_idx = 0
    total_uploaded = 0
    prev_runs_sec = 0.0
    empty_retries = 0
    last_err = ""
    tracker = {"current_run_sec": 0.0}

    def states(rec_st="run", fin_st="wait", clean_st="wait"):
        return [
            ("접수", "done"),
            ("시작 대기", "done"),
            ("폴백 분할 녹화", rec_st),
            ("종료·잔여 업로드", fin_st),
            ("정리", clean_st),
        ]

    if wait_done_note:
        await update_status(
            interaction,
            render_progress("live", user_folder, url, states("run"), wait_done_note),
            status_state,
        )

    while not (config.active_job and config.active_job.get("cancelled")):
        stream_url, _ = await get_stream_url(url)
        if config.active_job and config.active_job.get("cancelled"):
            break
        if not stream_url:
            empty_retries += 1
            if empty_retries >= 4:
                break
            if await sleep_with_cancel(30):
                break
            continue
        empty_retries = 0

        tracker["current_run_sec"] = 0.0
        pattern = str(seg_dir / f"part_{run_idx:03d}_%03d.mkv")
        run_idx += 1
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-loglevel", "error",
            "-reconnect", "1",
            "-reconnect_streamed", "1",
            "-reconnect_delay_max", "15",
            "-i", stream_url,
            "-c", "copy",
            "-f", "segment",
            "-segment_time", str(config.SEGMENT_SECONDS),
            "-reset_timestamps", "1",
            "-progress", "pipe:1",
            "-nostats",
            pattern,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        if config.active_job is not None:
            config.active_job["procs"].add(proc)
            if config.active_job.get("cancelled"):
                terminate_proc(proc)
        prog_task = asyncio.create_task(read_ffmpeg_progress(proc, tracker))

        while proc.returncode is None:
            if config.active_job and config.active_job.get("cancelled"):
                terminate_proc(proc)
                break
            try:
                await asyncio.wait_for(proc.wait(), timeout=30)
            except asyncio.TimeoutError:
                up, err = await upload_completed_segments(seg_dir, remote_dir, keep_last=False)
                if up:
                    total_uploaded += up
                if err:
                    last_err = err
                run_sec = tracker["current_run_sec"]
                recorded_sec = prev_runs_sec + run_sec
                seg_sec = run_sec % config.SEGMENT_SECONDS if run_sec > 0 else 0.0
                seg_ratio = seg_sec / config.SEGMENT_SECONDS
                detail = (
                    f"📊 현재 조각: [{bar(seg_ratio)}] {int(seg_ratio * 100)}% ({int(seg_sec // 60)}/{config.SEGMENT_SECONDS // 60}분)\n"
                    f"⏱️ 누적 녹화: {fmt_duration(recorded_sec)} | 조각: {total_uploaded}개 완료\n"
                    f"💾 로컬 대기: {fmt_bytes(dir_size(seg_dir))} | 여유: {fmt_bytes(shutil.disk_usage(job_dir).free)} | 🕒 {time.strftime('%H:%M:%S')}"
                )
                await update_status(
                    interaction,
                    render_progress("live", user_folder, url, states("run"), detail),
                    status_state,
                )

        await prog_task
        _, err_bytes = await proc.communicate()
        if config.active_job is not None:
            config.active_job["procs"].discard(proc)

        prev_runs_sec += tracker["current_run_sec"]
        tracker["current_run_sec"] = 0.0
        up, err = await upload_completed_segments(seg_dir, remote_dir, keep_last=False)
        total_uploaded += up
        if err:
            last_err = err

        if config.active_job and config.active_job.get("cancelled"):
            break
        if proc.returncode == 0:
            break
        err_tail = err_bytes.decode(errors="ignore")[-200:]
        delay = 15 if ("403" in err_tail or "404" in err_tail or "end of file" in err_tail.lower()) else 20
        if await sleep_with_cancel(delay):
            break
        if delay == 20 and not any(seg_dir.glob("part_*.mkv")):
            break

    final_sec = prev_runs_sec + tracker["current_run_sec"]
    await update_status(
        interaction,
        render_progress(
            "live",
            user_folder,
            url,
            states("done", "run"),
            f"⏱️ 누적 녹화: {fmt_duration(final_sec)} | 업로드 완료: {total_uploaded}개",
        ),
        status_state,
    )
    up, err = await upload_completed_segments(seg_dir, remote_dir, keep_last=True)
    total_uploaded += up
    if err:
        last_err = err
    return total_uploaded, final_sec, last_err


async def record_live_sq(
    interaction: discord.Interaction,
    url: str,
    user_folder: str,
    remote_dir: str,
    job_dir: Path,
    status_state: dict,
    dash_pair: tuple[str, str, dict],
) -> tuple[str, int, float, str]:
    v_base, a_base, headers = dash_pair
    work_dir = job_dir / "work"
    seg_dir = job_dir / "segments"
    work_dir.mkdir(parents=True, exist_ok=True)
    seg_dir.mkdir(parents=True, exist_ok=True)

    connector = aiohttp.TCPConnector(limit=12)
    async with aiohttp.ClientSession(headers=headers, connector=connector) as session:
        start_info = await find_start_seq(session, v_base, a_base)
        if not start_info:
            return "fallback", 0, 0.0, ""

        sq, head_seq, head_ms = start_info
        seg_dur = (head_ms / 1000.0 / head_seq) if (head_ms > 0 and head_seq > 0) else 2.0
        seg_dur = max(0.5, min(15.0, seg_dur))
        dur_probed = False

        upload_queue: asyncio.Queue[Path | None] = asyncio.Queue()
        upload_stats = {"uploaded": 0, "err": ""}

        async def upload_worker():
            while True:
                item = await upload_queue.get()
                if item is None:
                    upload_queue.task_done()
                    break
                try:
                    code, _, err = await run_cmd("rclone", "move", str(item), f"{remote_dir}/", is_upload=True)
                    if code == 0:
                        upload_stats["uploaded"] += 1
                    else:
                        upload_stats["err"] = err
                finally:
                    upload_queue.task_done()

        uploader = asyncio.create_task(upload_worker())

        part_idx = 0
        chunk_segs = 0
        chunk_sec = 0.0
        total_sec = 0.0
        skipped = 0
        caught_up = False
        edge_idle_sec = 0.0
        edge_check_acc = 0.0
        consecutive_404 = 0
        consecutive_refresh = 0
        consecutive_net_err = 0
        last_err = ""
        last_status_ts = 0.0

        v_path = work_dir / f"v_{part_idx:03d}.mp4"
        a_path = work_dir / f"a_{part_idx:03d}.m4a"
        vf = open(v_path, "wb")
        af = open(a_path, "wb")

        def make_states(catch_st: str, live_st: str, fin_st: str = "wait", clean_st: str = "wait"):
            return [
                ("접수", "done"),
                ("시작 대기", "done"),
                ("과거 추격·분할", catch_st),
                ("실시간 유지·분할", live_st),
                ("종료·잔여 업로드", fin_st),
                ("정리", clean_st),
            ]

        async def flush_current_chunk(close_only: bool = False):
            nonlocal vf, af, v_path, a_path, part_idx, chunk_segs, chunk_sec, last_err
            try:
                vf.close()
                af.close()
            except OSError:
                pass
            if close_only or chunk_segs == 0:
                v_path.unlink(missing_ok=True)
                a_path.unlink(missing_ok=True)
            else:
                out_mkv = seg_dir / f"part_{part_idx:03d}.mkv"
                ok, merr = await mux_chunk(v_path, a_path, out_mkv)
                v_path.unlink(missing_ok=True)
                a_path.unlink(missing_ok=True)
                if ok:
                    await upload_queue.put(out_mkv)
                    part_idx += 1
                else:
                    last_err = f"병합 실패: {merr[:200]}"
            chunk_segs = 0
            chunk_sec = 0.0
            if not close_only:
                v_path = work_dir / f"v_{part_idx:03d}.mp4"
                a_path = work_dir / f"a_{part_idx:03d}.m4a"
                vf = open(v_path, "wb")
                af = open(a_path, "wb")

        async def refresh_urls() -> bool:
            nonlocal v_base, a_base, session, headers, consecutive_refresh, last_err
            consecutive_refresh += 1
            if consecutive_refresh > 5:
                last_err = "URL 재발급 5회 초과"
                return False
            info, ierr = await get_video_info(url, live_from_start=True)
            if not info:
                last_err = ierr
                return False
            if info.get("live_status") in ("was_live", "not_live", "post_live"):
                return False
            pair = extract_dash_pair(info)
            if not pair:
                last_err = "DASH URL 재추출 실패"
                return False
            v_base, a_base, new_headers = pair
            if new_headers != headers:
                headers = new_headers
                await session.close()
                session = aiohttp.ClientSession(headers=headers, connector=aiohttp.TCPConnector(limit=12))
            consecutive_refresh = 0
            return True

        async def emit_status(force: bool = False):
            nonlocal last_status_ts
            now = time.time()
            if not force and (now - last_status_ts) < config.STATUS_INTERVAL_SEC:
                return
            last_status_ts = now
            seg_ratio = min(1.0, chunk_sec / config.SEGMENT_SECONDS)
            behind_sec = max(0.0, (head_seq - sq) * seg_dur) if head_seq >= sq else 0.0
            if caught_up:
                st = make_states("done", "run")
                phase_line = f"🟢 실시간 유지 중 (sq {sq})"
            else:
                st = make_states("run", "wait")
                phase_line = f"⏩ 과거 추격 중 (sq {sq}/{head_seq} | 남음: 약 {fmt_duration(behind_sec)})"
            extra = (
                f"{phase_line}\n"
                f"📊 현재 조각: [{bar(seg_ratio)}] {int(seg_ratio * 100)}% ({int(chunk_sec // 60)}/{config.SEGMENT_SECONDS // 60}분)\n"
                f"⏱️ 누적 수신: {fmt_duration(total_sec)} | 업로드 완료: {upload_stats['uploaded']}개 (대기 {upload_queue.qsize()}개)\n"
                f"💾 로컬: {fmt_bytes(dir_size(job_dir))} | 여유: {fmt_bytes(shutil.disk_usage(job_dir).free)} | 🕒 {time.strftime('%H:%M:%S')}"
            )
            if skipped:
                extra += f"\n⚠️ 누락/만료 스킵: {skipped}조각"
            await update_status(interaction, render_progress("live", user_folder, url, st, extra), status_state)

        try:
            await emit_status(force=True)
            while not (config.active_job and config.active_job.get("cancelled")):
                free_bytes = shutil.disk_usage(job_dir).free
                if free_bytes < config.MIN_FREE_WAIT_BYTES:
                    if not upload_queue.empty() or (config.active_job and config.active_job.get("upload_proc") is not None):
                        await emit_status(force=True)
                        if await sleep_with_cancel(10):
                            break
                        continue
                    if free_bytes < config.MIN_FREE_STOP_BYTES:
                        last_err = f"S7 여유 공간 부족 ({fmt_bytes(free_bytes)})"
                        break

                if head_seq >= sq and (head_seq - sq) <= 3:
                    if not caught_up:
                        caught_up = True
                        await emit_status(force=True)

                batch_size = config.SQ_CATCHUP_CONCURRENCY if (head_seq - sq >= 8) else 1
                if head_seq >= sq:
                    batch_sqs = list(range(sq, min(sq + batch_size, head_seq + 1)))
                else:
                    batch_sqs = [sq]

                results = await asyncio.gather(*(fetch_pair(session, v_base, a_base, s) for s in batch_sqs))
                need_refresh = False
                progressed = False
                hit_edge = False
                stream_ended = False

                for s, (vst, vdata, vhs, vhm), (ast, adata, ahs, ahm) in results:
                    if config.active_job and config.active_job.get("cancelled"):
                        break
                    for h in (vhs, ahs):
                        if h > head_seq:
                            head_seq = h
                    if vhm > head_ms:
                        head_ms = vhm

                    if vst == 403 or ast == 403:
                        need_refresh = True
                        break

                    if vst == 200 and ast == 200 and vdata and adata:
                        if not dur_probed:
                            dur_probed = True
                            tmp_p = work_dir / "probe_v.mp4"
                            tmp_p.write_bytes(vdata)
                            pd = await probe_seg_duration(tmp_p)
                            tmp_p.unlink(missing_ok=True)
                            if pd is not None:
                                seg_dur = pd
                            elif head_ms > 0 and head_seq > 0:
                                seg_dur = max(0.5, min(15.0, head_ms / 1000.0 / head_seq))

                        vf.write(vdata)
                        af.write(adata)
                        chunk_segs += 1
                        chunk_sec += seg_dur
                        total_sec += seg_dur
                        sq = s + 1
                        progressed = True
                        consecutive_404 = 0
                        consecutive_net_err = 0
                        edge_idle_sec = 0.0
                        edge_check_acc = 0.0

                        if chunk_sec >= config.SEGMENT_SECONDS:
                            await flush_current_chunk(close_only=False)
                            await emit_status(force=True)
                        continue

                    if vst in (404, 410) or ast in (404, 410):
                        if head_seq >= 0 and s <= head_seq - 3:
                            skipped += 1
                            sq = s + 1
                            consecutive_404 += 1
                            if consecutive_404 >= 15:
                                refreshed = await find_start_seq(session, v_base, a_base)
                                if not refreshed:
                                    stream_ended = True
                                    break
                                sq, head_seq, head_ms = refreshed
                                consecutive_404 = 0
                            break
                        hit_edge = True
                        break

                    if vst == 0 or ast == 0 or vst >= 500 or ast >= 500:
                        consecutive_net_err += 1
                        if consecutive_net_err >= 5:
                            need_refresh = True
                            consecutive_net_err = 0
                        else:
                            await sleep_with_cancel(2.0)
                        break

                    hit_edge = True
                    break

                if config.active_job and config.active_job.get("cancelled"):
                    break
                if stream_ended:
                    break
                if need_refresh:
                    if not await refresh_urls():
                        break
                    continue

                if not progressed and hit_edge:
                    if not caught_up:
                        caught_up = True
                        await emit_status(force=True)
                    wait_s = max(1.0, min(seg_dur, 3.0))
                    if await sleep_with_cancel(wait_s):
                        break
                    edge_idle_sec += wait_s
                    edge_check_acc += wait_s
                    if edge_check_acc >= config.EDGE_STATUS_CHECK_SEC:
                        edge_check_acc = 0.0
                        info, _ = await get_video_info(url, live_from_start=False)
                        if info and info.get("live_status") in ("was_live", "not_live", "post_live"):
                            break
                    if edge_idle_sec >= config.EDGE_IDLE_MAX_SEC:
                        break
                elif progressed and not caught_up:
                    await emit_status(force=False)
                elif progressed and caught_up:
                    await emit_status(force=False)
                    if head_seq >= sq and (head_seq - sq) <= 1:
                        await sleep_with_cancel(max(0.5, min(seg_dur * 0.5, 2.0)))

            await update_status(
                interaction,
                render_progress(
                    "live",
                    user_folder,
                    url,
                    make_states("done", "done", "run"),
                    f"⏱️ 누적 수신: {fmt_duration(total_sec)} | 잔여 병합·업로드 정리 중...",
                ),
                status_state,
            )
            if chunk_segs > 0:
                await flush_current_chunk(close_only=False)
            await flush_current_chunk(close_only=True)
            await upload_queue.put(None)
            try:
                await asyncio.wait_for(uploader, timeout=90)
            except asyncio.TimeoutError:
                up_proc = config.active_job.get("upload_proc") if config.active_job else None
                terminate_proc(up_proc)
                uploader.cancel()
                last_err = last_err or "잔여 업로드 대기 시간 초과"
        finally:
            try:
                vf.close()
                af.close()
            except Exception:
                pass
            if not uploader.done():
                uploader.cancel()
            await session.close()

        final_err = last_err or upload_stats["err"]
        return "done", upload_stats["uploaded"], total_sec, final_err


async def download_vod(
    interaction: discord.Interaction,
    target_url: str,
    user_folder: str,
    target_remote: str,
    job_dir: Path,
    status_state: dict,
    prefix_note: str = "",
):
    cmd = [
        "yt-dlp", "-f", "bv*[height<=1080]+ba/b[height<=1080]/b", "-N", "4",
        "--merge-output-format", "mp4", "--no-playlist", "--no-progress",
        "-o", f"{job_dir}/%(title).50s [%(id)s].%(ext)s", target_url,
    ]
    dl_start = time.time()
    dl_task = asyncio.create_task(run_cmd(*cmd, track_job=True))
    while not dl_task.done():
        try:
            await asyncio.wait_for(asyncio.shield(dl_task), timeout=15)
        except asyncio.TimeoutError:
            elapsed = int(time.time() - dl_start)
            detail = f"📦 수신 중: {fmt_bytes(dir_size(job_dir))} | ⏱️ 경과: {elapsed // 60}분 {elapsed % 60}초"
            if prefix_note:
                detail = f"{prefix_note}\n{detail}"
            await update_status(
                interaction,
                render_progress(
                    "vod", user_folder, target_url,
                    [("접수", "done"), ("다운로드", "run"), ("업로드", "wait"), ("정리", "wait")],
                    detail,
                ),
                status_state,
            )
    code, _, err = await dl_task
    if config.active_job and config.active_job.get("cancelled"):
        await update_status(
            interaction,
            render_progress("vod", user_folder, target_url, [("접수", "done"), ("다운로드", "err"), ("업로드", "wait"), ("정리", "done")], "사용자 취소됨"),
            status_state,
        )
        return
    if code != 0 or not any(job_dir.iterdir()):
        await update_status(
            interaction,
            render_progress("vod", user_folder, target_url, [("접수", "done"), ("다운로드", "err"), ("업로드", "wait"), ("정리", "done")], f"```{err or '파일 없음'}```"),
            status_state,
        )
        return

    await update_status(
        interaction,
        render_progress("vod", user_folder, target_url, [("접수", "done"), ("다운로드", "done"), ("업로드", "run"), ("정리", "wait")], prefix_note),
        status_state,
    )
    code, _, err = await run_cmd("rclone", "move", str(job_dir), target_remote, is_upload=True)
    if code != 0:
        await update_status(
            interaction,
            render_progress("vod", user_folder, target_url, [("접수", "done"), ("다운로드", "done"), ("업로드", "err"), ("정리", "wait")], f"```{err}```"),
            status_state,
        )
        return

    save_loc = await format_save_location(target_remote)
    await update_status(
        interaction,
        render_progress("vod", user_folder, target_url, [("접수", "done"), ("다운로드", "done"), ("업로드", "done"), ("정리", "done")], save_loc),
        status_state,
    )

from collections import deque
import json
from pathlib import Path
import subprocess
import threading
import time
import urllib.parse
import urllib.request

import streamlit as st

APP_DIR = Path(__file__).resolve().parent
UPLOAD_DIR = APP_DIR / "uploads"
PREP_DIR = UPLOAD_DIR / "prepared"
UPLOAD_DIR.mkdir(exist_ok=True)
PREP_DIR.mkdir(exist_ok=True)

VIDEO_EXTENSIONS = ["mp4", "flv", "mov", "mkv", "webm"]
DEFAULT_RTMP_URL = "rtmp://a.rtmp.youtube.com/live2"
TARGET_FPS = 24


def safe_filename(name: str, fallback: str = "media.mp4") -> str:
    """Sanitize a filename so it is safe to store on disk."""
    base = Path(name).name
    allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._- ()"
    cleaned = "".join(c if c in allowed else "_" for c in base).strip()
    return cleaned or fallback


def clear_slot_files(pattern: str) -> None:
    """Remove previously saved files matching a slot pattern to save disk space."""
    for old_file in UPLOAD_DIR.glob(pattern):
        if old_file.is_file():
            try:
                old_file.unlink()
            except OSError:
                pass


def is_html_file(path: Path) -> bool:
    """Detect HTML error/login pages masquerading as downloaded media."""
    try:
        with open(path, "rb") as f:
            head = f.read(512).lstrip().lower()
        return head.startswith(b"<!doctype html") or head.startswith(b"<html")
    except OSError:
        return False


def save_uploaded_media(uploaded_file, prefix: str, slot: int, default_ext: str) -> str:
    """Save an uploaded video or audio file to a slot, replacing older files in that slot."""
    original = safe_filename(uploaded_file.name, f"{prefix}_{slot}{default_ext}")
    stem = Path(original).stem
    suffix = Path(original).suffix.lower() or default_ext
    clear_slot_files(f"{prefix}_{slot}_*")

    target = UPLOAD_DIR / f"{prefix}_{slot}_{stem}{suffix}"
    with open(target, "wb") as f:
        f.write(uploaded_file.getbuffer())
    return str(target)


def download_video_from_url(url: str, slot: int, filename_hint: str = "") -> str:
    """Download a video from a direct HTTP(S) URL or Google Drive share link."""
    url = url.strip()
    if not url:
        raise ValueError("Link video kosong.")

    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Link harus diawali http:// atau https://")

    hint = filename_hint.strip()
    if not hint:
        hint = Path(urllib.parse.unquote(parsed.path)).name or f"video_{slot}.mp4"
    hint = safe_filename(hint, f"video_{slot}.mp4")
    if not Path(hint).suffix:
        hint += ".mp4"

    clear_slot_files(f"video_{slot}_*")

    if "drive.google.com" in parsed.netloc or "docs.google.com" in parsed.netloc:
        try:
            import gdown
        except ImportError as exc:
            raise RuntimeError("Library gdown belum terpasang. Pastikan gdown ada di requirements.txt.") from exc

        target = UPLOAD_DIR / f"video_{slot}_drive_{hint}"
        result = gdown.download(url=url, output=str(target), quiet=True, fuzzy=True)
        if not result or not target.exists() or target.stat().st_size == 0 or is_html_file(target):
            clear_slot_files(f"video_{slot}_*")
            raise RuntimeError("Google Drive gagal diunduh. Pastikan akses disetel 'Anyone with the link'.")
        return str(target)

    target = UPLOAD_DIR / f"video_{slot}_link_{hint}"
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=60) as response, open(target, "wb") as out:
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            out.write(chunk)

    if not target.exists() or target.stat().st_size == 0 or is_html_file(target):
        clear_slot_files(f"video_{slot}_*")
        raise RuntimeError("Link tidak menghasilkan file video yang valid.")
    return str(target)


def make_concat_playlist(paths: list[str], playlist_name: str, repeat_count: int = 1) -> str:
    """Create an FFmpeg concat demuxer playlist file."""
    playlist = UPLOAD_DIR / playlist_name
    repeats = max(1, int(repeat_count))
    with open(playlist, "w", encoding="utf-8") as f:
        for _ in range(repeats):
            for path in paths:
                escaped = Path(path).resolve().as_posix().replace("'", "'\\''")
                f.write(f"file '{escaped}'\n")
    return str(playlist)


def probe_media_info(path: str) -> dict:
    """Inspect duration and stream presence of a media file using ffprobe."""
    info = {"duration": 0.0, "has_video": False, "has_audio": False}
    try:
        res = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-show_entries", "format=duration:stream=codec_type",
                "-of", "json",
                path,
            ],
            capture_output=True,
            text=True,
            timeout=20,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return info
        data = json.loads(res.stdout)
        dur = float(data.get("format", {}).get("duration") or 0.0)
        streams = data.get("streams", [])
        info["duration"] = max(0.0, dur)
        info["has_video"] = any(s.get("codec_type") == "video" for s in streams)
        info["has_audio"] = any(s.get("codec_type") == "audio" for s in streams)
    except Exception:
        pass
    return info


def get_video_dimensions(is_shorts: bool, resolution: str) -> tuple[int, int, str, str]:
    """Return target (width, height, bitrate, bufsize) for encoding."""
    if is_shorts:
        return 720, 1280, "2500k", "3600k"
    if resolution == "1080p":
        return 1920, 1080, "2500k", "3600k"
    return 1280, 720, "2000k", "3000k"


def get_video_filter(is_shorts: bool, resolution: str) -> str:
    """Build FFmpeg scale/pad/fps video filter for uniform CFR frames."""
    w, h, _, _ = get_video_dimensions(is_shorts, resolution)
    return (
        f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={TARGET_FPS},format=yuv420p"
    )


def build_seamless_video_prep_command(
    video_paths: list[str],
    output_ts: str,
    is_shorts: bool,
    resolution: str,
    fade_seconds: float,
    loop_seam: bool,
    include_audio: bool,
) -> list[str]:
    """Build an FFmpeg command that normalizes and optionally crossfades videos into a seamless MPEG-TS."""
    _, _, bitrate, bufsize = get_video_dimensions(is_shorts, resolution)
    vf_base = get_video_filter(is_shorts, resolution)
    infos = [probe_media_info(p) for p in video_paths]
    durations = [info["duration"] for info in infos]
    all_known = all(d > 0.2 for d in durations)

    effective_fade = max(0.0, float(fade_seconds))
    if not all_known:
        effective_fade = 0.0
    elif len(video_paths) == 1:
        if not loop_seam or durations[0] < 1.5:
            effective_fade = 0.0
        else:
            effective_fade = min(effective_fade, round(durations[0] / 3.2, 2))
    else:
        min_dur = min(durations)
        if min_dur < 1.5:
            effective_fade = 0.0
        else:
            effective_fade = min(effective_fade, round(min_dur / 3.2, 2))

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "warning"]
    for p in video_paths:
        cmd += ["-i", p]

    filter_parts: list[str] = []
    v_labels: list[str] = []
    a_labels: list[str] = []

    for idx, info in enumerate(infos):
        v_lbl = f"v{idx}"
        filter_parts.append(f"[{idx}:v]{vf_base},setpts=PTS-STARTPTS[{v_lbl}]")
        v_labels.append(f"[{v_lbl}]")

        if include_audio:
            a_lbl = f"a{idx}"
            if info["has_audio"]:
                filter_parts.append(
                    f"[{idx}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,asetpts=PTS-STARTPTS[{a_lbl}]"
                )
            else:
                dur = max(0.5, info["duration"] or 5.0)
                filter_parts.append(
                    f"anullsrc=channel_layout=stereo:sample_rate=48000,atrim=duration={dur:.3f},asetpts=PTS-STARTPTS[{a_lbl}]"
                )
            a_labels.append(f"[{a_lbl}]")

    if len(video_paths) == 1:
        curr_v = "v0"
        curr_a = "a0" if include_audio else ""
        total_dur = durations[0]
    elif effective_fade > 0.05:
        curr_v = "v0"
        curr_a = "a0" if include_audio else ""
        acc_dur = durations[0]
        for idx in range(1, len(video_paths)):
            offset = max(0.05, acc_dur - effective_fade)
            next_v = f"vx{idx}"
            filter_parts.append(
                f"[{curr_v}][v{idx}]xfade=transition=fade:duration={effective_fade:.3f}:offset={offset:.3f}[{next_v}]"
            )
            curr_v = next_v
            if include_audio:
                next_a = f"ax{idx}"
                filter_parts.append(f"[{curr_a}][a{idx}]acrossfade=d={effective_fade:.3f}[{next_a}]")
                curr_a = next_a
            acc_dur = offset + durations[idx]
        total_dur = acc_dur
    else:
        if include_audio:
            interleaved = "".join(f"{v_labels[i]}{a_labels[i]}" for i in range(len(video_paths)))
            filter_parts.append(f"{interleaved}concat=n={len(video_paths)}:v=1:a=1[vc][ac]")
            curr_v, curr_a = "vc", "ac"
        else:
            joined = "".join(v_labels)
            filter_parts.append(f"{joined}concat=n={len(video_paths)}:v=1:a=0[vc]")
            curr_v, curr_a = "vc", ""
        total_dur = sum(durations) if all_known else 0.0

    # Fold the last D seconds smoothly into the first D seconds so loop boundaries have zero jump.
    if loop_seam and effective_fade > 0.05 and total_dur > (effective_fade * 2.5):
        seam_offset = max(0.05, total_dur - (2.0 * effective_fade))
        filter_parts.extend([
            f"[{curr_v}]split=2[vs1][vs2]",
            f"[vs1]trim=start=0:duration={effective_fade:.3f},setpts=PTS-STARTPTS[vhead]",
            f"[vs2]trim=start={effective_fade:.3f},setpts=PTS-STARTPTS[vbody]",
            f"[vbody][vhead]xfade=transition=fade:duration={effective_fade:.3f}:offset={seam_offset:.3f}[vout]",
        ])
        out_v = "[vout]"
        if include_audio:
            filter_parts.extend([
                f"[{curr_a}]asplit=2[as1][as2]",
                f"[as1]atrim=start=0:duration={effective_fade:.3f},asetpts=PTS-STARTPTS[ahead]",
                f"[as2]atrim=start={effective_fade:.3f},asetpts=PTS-STARTPTS[abody]",
                f"[abody][ahead]acrossfade=d={effective_fade:.3f}[aout]",
            ])
            out_a = "[aout]"
        else:
            out_a = ""
    else:
        out_v = f"[{curr_v}]"
        out_a = f"[{curr_a}]" if include_audio else ""

    cmd += [
        "-filter_complex", ";".join(filter_parts),
        "-map", out_v,
    ]
    if include_audio and out_a:
        cmd += ["-map", out_a]
    else:
        cmd += ["-an"]

    cmd += [
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-pix_fmt", "yuv420p",
        "-profile:v", "main",
        "-threads", "2",
        "-b:v", bitrate,
        "-maxrate", bitrate,
        "-bufsize", bufsize,
        "-g", str(TARGET_FPS * 2),
        "-keyint_min", str(TARGET_FPS * 2),
        "-sc_threshold", "0",
    ]
    if include_audio:
        cmd += ["-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2"]
    cmd += ["-f", "mpegts", output_ts]
    return cmd


def build_seamless_audio_prep_command(
    audio_paths: list[str],
    output_ts: str,
    fade_seconds: float,
    loop_seam: bool,
) -> list[str]:
    """Build an FFmpeg command that merges MP3s into a seamless MPEG-TS AAC stream."""
    durations = [probe_media_info(p)["duration"] for p in audio_paths]
    all_known = all(d > 0.2 for d in durations)

    effective_fade = max(0.0, float(fade_seconds))
    if not all_known:
        effective_fade = 0.0
    elif len(audio_paths) == 1:
        effective_fade = min(effective_fade, round(durations[0] / 3.2, 2)) if loop_seam and durations[0] >= 1.5 else 0.0
    else:
        min_dur = min(durations)
        effective_fade = min(effective_fade, round(min_dur / 3.2, 2)) if min_dur >= 1.5 else 0.0

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "warning"]
    for p in audio_paths:
        cmd += ["-i", p]

    filter_parts: list[str] = []
    for idx in range(len(audio_paths)):
        filter_parts.append(
            f"[{idx}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,asetpts=PTS-STARTPTS[a{idx}]"
        )

    if len(audio_paths) == 1:
        curr_a = "a0"
        total_dur = durations[0]
    elif effective_fade > 0.05:
        curr_a = "a0"
        acc_dur = durations[0]
        for idx in range(1, len(audio_paths)):
            next_a = f"ax{idx}"
            filter_parts.append(f"[{curr_a}][a{idx}]acrossfade=d={effective_fade:.3f}[{next_a}]")
            curr_a = next_a
            acc_dur = max(0.05, acc_dur - effective_fade) + durations[idx]
        total_dur = acc_dur
    else:
        joined = "".join(f"[a{i}]" for i in range(len(audio_paths)))
        filter_parts.append(f"{joined}concat=n={len(audio_paths)}:v=0:a=1[ac]")
        curr_a = "ac"
        total_dur = sum(durations) if all_known else 0.0

    if loop_seam and effective_fade > 0.05 and total_dur > (effective_fade * 2.5):
        filter_parts.extend([
            f"[{curr_a}]asplit=2[as1][as2]",
            f"[as1]atrim=start=0:duration={effective_fade:.3f},asetpts=PTS-STARTPTS[ahead]",
            f"[as2]atrim=start={effective_fade:.3f},asetpts=PTS-STARTPTS[abody]",
            f"[abody][ahead]acrossfade=d={effective_fade:.3f}[aout]",
        ])
        out_a = "[aout]"
    else:
        out_a = f"[{curr_a}]"

    cmd += [
        "-filter_complex", ";".join(filter_parts),
        "-map", out_a,
        "-vn",
        "-c:a", "aac",
        "-b:a", "128k",
        "-ar", "48000",
        "-ac", "2",
        "-f", "mpegts",
        output_ts,
    ]
    return cmd


def build_stream_from_prepared_ts(
    mode: str,
    prepared_video_ts: str,
    prepared_audio_ts: str | None,
    rtmp_base_url: str,
    stream_key: str,
    playback_mode: str,
    repeat_count: int,
    duration_hours: float | None,
) -> list[str]:
    """Build low-CPU copy-mode FFmpeg RTMP command from seamless pre-rendered MPEG-TS files."""
    base_url = rtmp_base_url.strip().rstrip("/") or DEFAULT_RTMP_URL
    output_url = f"{base_url}/{stream_key.strip()}"
    duration_seconds = int(duration_hours * 3600) if playback_mode == "Durasi streaming" and duration_hours else None

    if mode == "Video + MP3":
        audio_loop = str(max(0, repeat_count - 1)) if playback_mode == "Jumlah pengulangan" else "-1"
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel", "info",
            "-fflags", "+genpts",
            "-re",
            "-stream_loop", "-1",
            "-i", prepared_video_ts,
            "-fflags", "+genpts",
            "-re",
            "-stream_loop", audio_loop,
            "-i", prepared_audio_ts or "",
            "-map", "0:v:0",
            "-map", "1:a:0",
            "-c", "copy",
            "-bsf:a", "aac_adtstoasc",
        ]
        if duration_seconds:
            cmd += ["-t", str(duration_seconds)]
        elif playback_mode == "Jumlah pengulangan":
            cmd += ["-shortest"]
    else:
        loop_count = str(max(0, repeat_count - 1)) if playback_mode == "Jumlah pengulangan" else "-1"
        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel", "info",
            "-fflags", "+genpts",
            "-re",
            "-stream_loop", loop_count,
            "-i", prepared_video_ts,
            "-c", "copy",
            "-bsf:a", "aac_adtstoasc",
        ]
        if duration_seconds:
            cmd += ["-t", str(duration_seconds)]

    cmd += [
        "-flvflags", "no_duration_filesize",
        "-muxdelay", "0",
        "-muxpreload", "0",
        "-f", "flv",
        output_url,
    ]
    return cmd


def build_direct_ffmpeg_command(
    mode: str,
    video_paths: list[str],
    audio_paths: list[str],
    rtmp_base_url: str,
    stream_key: str,
    is_shorts: bool,
    resolution: str,
    playback_mode: str,
    repeat_count: int,
    duration_hours: float | None,
) -> list[str]:
    """Build direct live-transcode FFmpeg command without pre-rendering."""
    base_url = rtmp_base_url.strip().rstrip("/") or DEFAULT_RTMP_URL
    output_url = f"{base_url}/{stream_key.strip()}"
    duration_seconds = int(duration_hours * 3600) if playback_mode == "Durasi streaming" and duration_hours else None
    _, _, bitrate, bufsize = get_video_dimensions(is_shorts, resolution)
    vf_filter = get_video_filter(is_shorts, resolution)

    encode_args = [
        "-c:v", "libx264",
        "-preset", "ultrafast",
        "-tune", "zerolatency",
        "-r", str(TARGET_FPS),
        "-pix_fmt", "yuv420p",
        "-profile:v", "main",
        "-threads", "2",
        "-b:v", bitrate,
        "-maxrate", bitrate,
        "-bufsize", bufsize,
        "-g", str(TARGET_FPS * 2),
        "-keyint_min", str(TARGET_FPS * 2),
        "-sc_threshold", "0",
        "-vf", vf_filter,
        "-c:a", "aac",
        "-b:a", "128k",
        "-ar", "48000",
        "-ac", "2",
        "-af", "aresample=async=1:first_pts=0",
        "-fps_mode", "cfr",
        "-max_interleave_delta", "0",
        "-avoid_negative_ts", "make_zero",
    ]

    if mode == "Video + MP3":
        if playback_mode == "Jumlah pengulangan":
            audio_playlist = make_concat_playlist(audio_paths, "audio_playlist.txt", repeat_count)
            audio_loop_args: list[str] = []
        else:
            audio_playlist = make_concat_playlist(audio_paths, "audio_playlist.txt", 1)
            audio_loop_args = ["-stream_loop", "-1"]

        cmd = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel", "info",
            "-fflags", "+genpts",
            "-re",
            "-stream_loop", "-1",
            "-i", video_paths[0],
            "-fflags", "+genpts",
            "-re",
            *audio_loop_args,
            "-f", "concat",
            "-safe", "0",
            "-i", audio_playlist,
            "-map", "0:v:0",
            "-map", "1:a:0",
            *encode_args,
        ]
        if duration_seconds:
            cmd += ["-t", str(duration_seconds)]
        elif playback_mode == "Jumlah pengulangan":
            cmd += ["-shortest"]
    else:
        repeats = repeat_count if playback_mode == "Jumlah pengulangan" else 1
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "info", "-fflags", "+genpts", "-re"]

        if len(video_paths) == 1:
            loop_val = str(max(0, repeats - 1)) if playback_mode == "Jumlah pengulangan" else "-1"
            cmd += ["-stream_loop", loop_val, "-i", video_paths[0]]
        else:
            playlist = make_concat_playlist(video_paths, "playlist.txt", repeats)
            if playback_mode != "Jumlah pengulangan":
                cmd += ["-stream_loop", "-1"]
            cmd += ["-f", "concat", "-safe", "0", "-i", playlist]

        cmd += encode_args
        if duration_seconds:
            cmd += ["-t", str(duration_seconds)]

    cmd += [
        "-flvflags", "no_duration_filesize",
        "-muxdelay", "0",
        "-muxpreload", "0",
        "-f", "flv",
        output_url,
    ]
    return cmd


class StreamManager:
    """Thread-safe FFmpeg process and log manager persisted across Streamlit reruns."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.process: subprocess.Popen | None = None
        self.active: bool = False
        self.stop_requested: bool = False
        self.logs: deque[str] = deque(maxlen=200)

    def is_running(self) -> bool:
        with self.lock:
            return self.active or (self.process is not None and self.process.poll() is None)

    def append_log(self, msg: str, secret: str = "") -> None:
        clean = msg.replace(secret, "***") if secret else msg
        with self.lock:
            self.logs.append(clean)

    def get_logs(self) -> list[str]:
        with self.lock:
            return list(self.logs)

    def _run_subprocess(self, cmd: list[str], secret: str = "") -> int:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        with self.lock:
            self.process = proc

        if proc.stdout:
            for raw_line in proc.stdout:
                line = raw_line.strip()
                if line:
                    self.append_log(line, secret)
        code = proc.wait()
        with self.lock:
            self.process = None
        return code

    def start(
        self,
        mode: str,
        video_paths: list[str],
        audio_paths: list[str],
        rtmp_base_url: str,
        stream_key: str,
        is_shorts: bool,
        resolution: str,
        playback_mode: str,
        repeat_count: int,
        duration_hours: float | None,
        seamless_mode: str,
        fade_seconds: float,
    ) -> None:
        with self.lock:
            if self.active or (self.process is not None and self.process.poll() is None):
                return
            self.active = True
            self.stop_requested = False
            self.logs.clear()

        def worker() -> None:
            try:
                use_prep = seamless_mode.startswith("Seamless Maksimal")
                loop_seam = playback_mode != "Jumlah pengulangan" or repeat_count > 1

                self.append_log(f"Mode: {mode} ({'Shorts 720x1280' if is_shorts else resolution})")
                self.append_log(f"Mode Loop: {seamless_mode}")

                if use_prep:
                    PREP_DIR.mkdir(exist_ok=True)
                    prep_video_ts = str(PREP_DIR / "seamless_video.ts")
                    prep_audio_ts = str(PREP_DIR / "seamless_audio.ts")

                    self.append_log(
                        f"Menyiapkan stream video bebas-jeda (crossfade {fade_seconds:.1f} dtk)..."
                        if fade_seconds > 0
                        else "Menyiapkan stream video bebas-jeda..."
                    )
                    prep_v_cmd = build_seamless_video_prep_command(
                        video_paths=video_paths,
                        output_ts=prep_video_ts,
                        is_shorts=is_shorts,
                        resolution=resolution,
                        fade_seconds=fade_seconds,
                        loop_seam=loop_seam,
                        include_audio=(mode != "Video + MP3"),
                    )
                    rc_v = self._run_subprocess(prep_v_cmd, stream_key)
                    if self.stop_requested:
                        self.append_log("Persiapan dibatalkan oleh pengguna.")
                        return
                    if rc_v != 0:
                        self.append_log(f"ERROR: Gagal menyiapkan video seamless (kode {rc_v}).")
                        return

                    audio_ts_arg: str | None = None
                    if mode == "Video + MP3":
                        self.append_log("Menyiapkan playlist MP3 bebas-jeda...")
                        prep_a_cmd = build_seamless_audio_prep_command(
                            audio_paths=audio_paths,
                            output_ts=prep_audio_ts,
                            fade_seconds=fade_seconds,
                            loop_seam=loop_seam,
                        )
                        rc_a = self._run_subprocess(prep_a_cmd, stream_key)
                        if self.stop_requested:
                            self.append_log("Persiapan dibatalkan oleh pengguna.")
                            return
                        if rc_a != 0:
                            self.append_log(f"ERROR: Gagal menyiapkan audio seamless (kode {rc_a}).")
                            return
                        audio_ts_arg = prep_audio_ts

                    stream_cmd = build_stream_from_prepared_ts(
                        mode=mode,
                        prepared_video_ts=prep_video_ts,
                        prepared_audio_ts=audio_ts_arg,
                        rtmp_base_url=rtmp_base_url,
                        stream_key=stream_key,
                        playback_mode=playback_mode,
                        repeat_count=repeat_count,
                        duration_hours=duration_hours,
                    )
                    self.append_log("Persiapan selesai! Mulai streaming ke YouTube (mode copy hemat CPU, tanpa jeda)...")
                else:
                    stream_cmd = build_direct_ffmpeg_command(
                        mode=mode,
                        video_paths=video_paths,
                        audio_paths=audio_paths,
                        rtmp_base_url=rtmp_base_url,
                        stream_key=stream_key,
                        is_shorts=is_shorts,
                        resolution=resolution,
                        playback_mode=playback_mode,
                        repeat_count=repeat_count,
                        duration_hours=duration_hours,
                    )
                    self.append_log("Menghubungkan langsung ke server RTMP YouTube...")

                rc_live = self._run_subprocess(stream_cmd, stream_key)
                self.append_log(f"FFmpeg berhenti dengan kode: {rc_live}", stream_key)
            except FileNotFoundError:
                self.append_log("ERROR: FFmpeg tidak ditemukan. Pastikan packages.txt berisi 'ffmpeg'.")
            except Exception as exc:
                self.append_log(f"Error: {exc}", stream_key)
            finally:
                with self.lock:
                    self.process = None
                    self.active = False
                self.append_log("Streaming selesai atau dihentikan.")

        threading.Thread(target=worker, daemon=True).start()

    def stop(self) -> None:
        with self.lock:
            self.stop_requested = True
            proc = self.process
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
            except Exception:
                pass
        with self.lock:
            self.process = None
            self.active = False


@st.cache_resource
def get_stream_manager() -> StreamManager:
    return StreamManager()


def get_latest_slot_file(pattern: str) -> str | None:
    candidates = sorted(UPLOAD_DIR.glob(pattern), key=lambda p: p.stat().st_mtime, reverse=True)
    return str(candidates[0]) if candidates else None


def render_video_slot_input(slot: int, title: str, key_prefix: str) -> str | None:
    """Render Upload / Direct Link / Google Drive controls for one video slot."""
    st.markdown(f"#### {title}")
    source = st.radio(
        f"Sumber {title}",
        ["Upload dari perangkat", "Link langsung", "Google Drive"],
        horizontal=True,
        key=f"{key_prefix}_source_{slot}",
        label_visibility="collapsed",
    )

    if source == "Upload dari perangkat":
        uploaded = st.file_uploader(
            f"Upload {title}",
            type=VIDEO_EXTENSIONS,
            label_visibility="collapsed",
            key=f"{key_prefix}_uploader_{slot}",
            help="Maksimal 600 MB per file agar proses upload dan streaming tetap stabil.",
        )
        if uploaded is not None:
            saved = save_uploaded_media(uploaded, "video", slot, ".mp4")
            st.session_state[f"{key_prefix}_path_{slot}"] = saved
            st.success(f"{title} siap: {uploaded.name}")
    elif source == "Link langsung":
        col_url, col_name = st.columns([3, 1])
        with col_url:
            video_url = st.text_input(
                f"URL {title}",
                placeholder="https://contoh.com/video.mp4",
                key=f"{key_prefix}_url_{slot}",
                label_visibility="collapsed",
            )
        with col_name:
            link_name = st.text_input(
                f"Nama file {title}",
                placeholder=f"video_{slot}.mp4",
                key=f"{key_prefix}_name_{slot}",
                label_visibility="collapsed",
            )
        if st.button(f"⬇️ Ambil {title} dari Link", key=f"{key_prefix}_btn_link_{slot}", use_container_width=True):
            try:
                with st.spinner(f"Mengunduh {title} ke server..."):
                    saved = download_video_from_url(video_url, slot, link_name)
                st.session_state[f"{key_prefix}_path_{slot}"] = saved
                st.success(f"{title} siap: {Path(saved).name}")
            except Exception as exc:
                st.error(f"Gagal mengambil {title}: {exc}")
    else:
        col_url, col_name = st.columns([3, 1])
        with col_url:
            drive_url = st.text_input(
                f"Link Google Drive {title}",
                placeholder="https://drive.google.com/file/d/.../view?usp=sharing",
                key=f"{key_prefix}_drive_url_{slot}",
                label_visibility="collapsed",
            )
        with col_name:
            drive_name = st.text_input(
                f"Nama file Drive {title}",
                placeholder=f"video_{slot}.mp4",
                key=f"{key_prefix}_drive_name_{slot}",
                label_visibility="collapsed",
            )
        if st.button(f"☁️ Ambil {title} dari Google Drive", key=f"{key_prefix}_btn_drive_{slot}", use_container_width=True):
            try:
                with st.spinner(f"Mengunduh {title} dari Google Drive..."):
                    saved = download_video_from_url(drive_url, slot, drive_name)
                st.session_state[f"{key_prefix}_path_{slot}"] = saved
                st.success(f"{title} siap: {Path(saved).name}")
            except Exception as exc:
                st.error(f"Gagal mengambil {title} dari Google Drive: {exc}")

    current = get_latest_slot_file(f"video_{slot}_*")
    if current:
        col_info, col_del = st.columns([5, 1])
        with col_info:
            st.caption(f"Aktif: {Path(current).name}")
        with col_del:
            if st.button("🗑️ Hapus", key=f"{key_prefix}_del_{slot}", use_container_width=True):
                clear_slot_files(f"video_{slot}_*")
                st.session_state.pop(f"{key_prefix}_path_{slot}", None)
                st.rerun()
    return get_latest_slot_file(f"video_{slot}_*")


def render_status_panel(manager: StreamManager) -> None:
    """Render live status indicator and FFmpeg logs."""
    running = manager.is_running()
    if running:
        st.info("🔴 Streaming / persiapan sedang berjalan...")
    elif st.session_state.pop("just_stopped_notice", False):
        st.warning("Streaming dihentikan.")

    if st.session_state.get("was_running") and not running:
        st.session_state["was_running"] = False
        st.rerun()
    st.session_state["was_running"] = running

    logs = manager.get_logs()
    if logs:
        st.text_area(
            "Log FFmpeg",
            value="\n".join(logs[-30:]),
            height=240,
            disabled=True,
            label_visibility="collapsed",
        )


def main() -> None:
    st.set_page_config(
        page_title="Live Streaming YouTube | Seamless Loop",
        page_icon="🎬",
        layout="wide",
    )

    st.title("🎬 YouTube Live Streaming (Seamless Loop)")
    st.caption("Streaming video berputar terus dengan mulus tanpa jeda menggunakan FFmpeg + MPEG-TS.")

    with st.expander("⚠️ Catatan Penting Streamlit Cloud", expanded=False):
        st.markdown(
            """
            - Gunakan **Seamless Maksimal** untuk menghilangkan jeda antar-loop dan antar-video (video dinormalkan sekali menjadi MPEG-TS, lalu diputar ulang dengan penggunaan CPU sangat rendah).
            - Jika memakai **Transisi Crossfade**, akhir video otomatis melebur halus kembali ke awal video sehingga loop terasa menyambung tanpa patahan.
            - Gunakan **720p** untuk menjaga penggunaan CPU tetap rendah di Streamlit Community Cloud.
            """
        )

    manager = get_stream_manager()

    st.markdown("### 1. PILIH MODE STREAMING")
    mode = st.radio(
        "Mode Streaming",
        ["5 Video Playlist", "Video + MP3"],
        horizontal=True,
        label_visibility="collapsed",
    )

    selected_paths: list[str] = []
    audio_paths: list[str] = []

    if mode == "5 Video Playlist":
        st.subheader("2. UPLOAD VIDEO / PLAYLIST (MIN. 1 VIDEO)")
        st.caption("Video dimainkan berurutan: Video 1 → Video 2 → Video 3 → Video 4 → Video 5 → kembali ke Video 1.")
        for slot in range(1, 6):
            path = render_video_slot_input(slot, f"Video {slot}", "playlist")
            if path:
                selected_paths.append(path)

        if selected_paths:
            st.write("**Playlist aktif:**")
            for idx, path in enumerate(selected_paths, 1):
                st.write(f"{idx}. {Path(path).name}")
        else:
            st.info("Belum ada video. Tambahkan minimal 1 video untuk memulai streaming.")
    else:
        st.subheader("2. UPLOAD VIDEO + MP3 (MIN. 1 VIDEO + 1 MP3)")
        st.caption("1 video background berputar terus tanpa jeda + playlist MP3 1 → 2 → 3 → 4 → 5.")
        video_path = render_video_slot_input(1, "Video Background", "bg")
        if video_path:
            selected_paths = [video_path]

        st.markdown("#### Daftar MP3 (1 – 5)")
        for slot in range(1, 6):
            uploaded_audio = st.file_uploader(
                f"MP3 {slot}",
                type=["mp3"],
                key=f"mp3_uploader_{slot}",
            )
            if uploaded_audio is not None:
                save_uploaded_media(uploaded_audio, "audio", slot, ".mp3")
                st.success(f"MP3 {slot} siap: {uploaded_audio.name}")

            audio_path = get_latest_slot_file(f"audio_{slot}_*.mp3")
            if audio_path:
                audio_paths.append(audio_path)
                col_a, col_d = st.columns([5, 1])
                with col_a:
                    st.caption(f"MP3 {slot} aktif: {Path(audio_path).name}")
                with col_d:
                    if st.button("🗑️ Hapus", key=f"del_mp3_{slot}", use_container_width=True):
                        clear_slot_files(f"audio_{slot}_*")
                        st.rerun()

    st.subheader("3. PENGATURAN SEAMLESS LOOP & STREAM KEY")
    col_loop, col_fade = st.columns([2, 1])
    with col_loop:
        seamless_mode = st.selectbox(
            "Kualitas Looping",
            [
                "Seamless Maksimal (Pre-render TS + Transisi Halus)",
                "Seamless Cepat (Langsung Stream Tanpa Pre-render)",
            ],
            index=0,
            help="Seamless Maksimal menyiapkan file MPEG-TS bebas jeda sebelum live agar pemakaian CPU saat streaming sangat ringan dan sambungan antar-loop benar-benar halus.",
        )
    with col_fade:
        fade_seconds = st.slider(
            "Transisi Crossfade Loop (detik)",
            min_value=0.0,
            max_value=3.0,
            value=1.0,
            step=0.5,
            disabled=not seamless_mode.startswith("Seamless Maksimal"),
            help="0.0 = sambungan langsung tanpa fade. >0 = akhir video melebur halus ke awal video.",
        )

    stream_key = st.text_input(
        "Stream Key YouTube",
        type="password",
        placeholder="Tempel Stream Key dari YouTube Studio",
    )

    col_fmt, col_res = st.columns(2)
    with col_fmt:
        is_shorts = st.checkbox("Mode Shorts (720x1280)")
    with col_res:
        resolution = st.selectbox(
            "Resolusi Landscape",
            ["720p", "1080p"],
            index=0,
            disabled=is_shorts,
            help="720p lebih ringan dan stabil di Streamlit Cloud.",
        )

    with st.expander("Pengaturan Server RTMP (Opsional)", expanded=False):
        rtmp_base_url = st.text_input("RTMP Server URL", value=DEFAULT_RTMP_URL)

    st.subheader("4. DURASI STREAMING")
    playback_mode = st.radio(
        "Jalankan streaming",
        ["Tanpa batas", "Jumlah pengulangan", "Durasi streaming"],
        horizontal=True,
    )

    repeat_count = 1
    duration_hours: float | None = None
    if playback_mode == "Jumlah pengulangan":
        repeat_count = int(
            st.number_input(
                "Jumlah pengulangan playlist",
                min_value=1,
                max_value=100000,
                value=1,
                step=1,
            )
        )
    elif playback_mode == "Durasi streaming":
        duration_hours = float(
            st.number_input(
                "Durasi streaming (jam)",
                min_value=0.01,
                max_value=720.0,
                value=1.0,
                step=0.5,
            )
        )

    streaming = manager.is_running()
    col1, col2 = st.columns(2)
    with col1:
        if st.button("▶️ Mulai Streaming", disabled=streaming, use_container_width=True):
            if not selected_paths:
                st.error("Upload atau ambil minimal 1 video terlebih dahulu!")
            elif mode == "Video + MP3" and not audio_paths:
                st.error("Upload minimal 1 file MP3 terlebih dahulu!")
            elif not stream_key.strip():
                st.error("Stream Key YouTube harus diisi!")
            else:
                manager.start(
                    mode=mode,
                    video_paths=selected_paths,
                    audio_paths=audio_paths,
                    rtmp_base_url=rtmp_base_url,
                    stream_key=stream_key.strip(),
                    is_shorts=is_shorts,
                    resolution=resolution,
                    playback_mode=playback_mode,
                    repeat_count=repeat_count,
                    duration_hours=duration_hours,
                    seamless_mode=seamless_mode,
                    fade_seconds=fade_seconds,
                )
                st.session_state["was_running"] = True
                time.sleep(0.3)
                st.rerun()

    with col2:
        if st.button("⏹️ Hentikan Streaming", disabled=not streaming, use_container_width=True):
            manager.stop()
            st.session_state["was_running"] = False
            st.session_state["just_stopped_notice"] = True
            st.rerun()

    if manager.is_running():
        @st.fragment(run_every=2)
        def live_status_fragment() -> None:
            render_status_panel(manager)

        live_status_fragment()
    else:
        render_status_panel(manager)


if __name__ == "__main__":
    main()

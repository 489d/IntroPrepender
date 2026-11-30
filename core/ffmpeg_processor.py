"""Hardened & optimized FFmpeg/FFprobe engine: multi-track fast copy, GPU accel, low-priority CPU."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.request
import zipfile
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Callable, List, Optional, Set, Tuple

from core.config import get_app_data_dir, prune_cache


LogCallback = Callable[[str], None]
ProgressCallback = Callable[[float], None]  # 0.0 .. 100.0

FFMPEG_WIN_ZIP_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"
FFMPEG_WIN_SHA256_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip.sha256"

MP4_SAFE_VIDEO_CODECS = {"h264", "hevc", "h265"}
MP4_SAFE_AUDIO_CODECS = {"aac", "mp3"}

_ACTIVE_PROCS_LOCK = threading.Lock()
_ACTIVE_PROCS: Set[subprocess.Popen] = set()

_GPU_PROBE_LOCK = threading.Lock()
_GPU_PROBE_DONE = False
_GPU_H264_ENCODER: Optional[str] = None


class ProcessingCancelledError(Exception):
    """Raised when the user cancels an active FFmpeg job."""


def terminate_active_ffmpeg(timeout: float = 2.0) -> None:
    """Synchronously terminate all running FFmpeg subprocesses (prevents orphan zombies on exit)."""
    with _ACTIVE_PROCS_LOCK:
        procs = list(_ACTIVE_PROCS)
    for proc in procs:
        try:
            if proc.poll() is None:
                proc.terminate()
        except Exception:
            pass
    for proc in procs:
        try:
            if proc.poll() is None:
                proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass
        except Exception:
            pass


def _subprocess_flags(low_priority: bool = False) -> int:
    """Hide console windows on Windows and optionally run FFmpeg at Below-Normal priority."""
    if os.name != "nt":
        return 0
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    if low_priority:
        flags |= getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000)
    return flags


def _cpu_thread_limit() -> str:
    """Reserve ~2 logical cores for Windows/OBS/games during CPU encoding."""
    cores = os.cpu_count() or 4
    return str(max(1, cores - 2))


def detect_gpu_h264_encoder(ffmpeg_bin: str) -> Optional[str]:
    """Run a 1-frame real smoke test to find a working GPU H.264 encoder (NVENC/QSV/AMF)."""
    global _GPU_PROBE_DONE, _GPU_H264_ENCODER
    with _GPU_PROBE_LOCK:
        if _GPU_PROBE_DONE:
            return _GPU_H264_ENCODER

        for candidate in ("h264_nvenc", "h264_qsv", "h264_amf"):
            cmd = [
                ffmpeg_bin,
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=black:s=256x256:r=30:d=0.05",
                "-frames:v",
                "1",
                "-pix_fmt",
                "yuv420p",
                "-c:v",
                candidate,
                "-f",
                "null",
                "-",
            ]
            try:
                res = subprocess.run(
                    cmd,
                    capture_output=True,
                    timeout=5.0,
                    creationflags=_subprocess_flags(low_priority=True),
                )
                if res.returncode == 0:
                    _GPU_H264_ENCODER = candidate
                    break
            except Exception:
                continue

        _GPU_PROBE_DONE = True
        return _GPU_H264_ENCODER


def _gpu_encoder_args(encoder: str) -> List[str]:
    if encoder == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "20"]
    if encoder == "h264_qsv":
        return ["-c:v", "h264_qsv", "-preset", "faster", "-global_quality", "20"]
    if encoder == "h264_amf":
        return ["-c:v", "h264_amf", "-quality", "balanced", "-rc", "cqp", "-qp_i", "20", "-qp_p", "20"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-threads", _cpu_thread_limit()]


def find_binary(name: str) -> Optional[str]:
    """Locate bundled ffmpeg/ffprobe first, then local/AppData bin/, then system PATH."""
    exe_name = f"{name}.exe" if os.name == "nt" else name
    candidates = []

    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass) / "bin" / exe_name)
        candidates.append(Path(meipass) / exe_name)

    if getattr(sys, "frozen", False):
        app_dir = Path(sys.executable).resolve().parent
    else:
        app_dir = Path(__file__).resolve().parent.parent
    candidates.append(app_dir / "bin" / exe_name)
    candidates.append(app_dir / exe_name)

    candidates.append(get_app_data_dir() / "bin" / exe_name)

    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)

    return shutil.which(name)


def download_ffmpeg_windows(
    dest_dir: Optional[Path] = None,
    log: Optional[LogCallback] = None,
) -> Tuple[Path, Path]:
    """Download official gyan.dev FFmpeg essentials ZIP, verify SHA-256, and extract binaries."""
    emit = log or (lambda _msg: None)
    target_dir = dest_dir or (get_app_data_dir() / "bin")
    target_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="ffmpeg_dl_") as tmp:
        zip_path = Path(tmp) / "ffmpeg-release-essentials.zip"
        emit("Скачивание FFmpeg (официальная сборка gyan.dev)...")

        req = urllib.request.Request(
            FFMPEG_WIN_ZIP_URL,
            headers={"User-Agent": "IntroPrepender/1.0"},
        )
        with urllib.request.urlopen(req, timeout=180) as resp, open(zip_path, "wb") as out_f:
            total = int(resp.headers.get("Content-Length") or 0)
            downloaded = 0
            last_pct = -1
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                out_f.write(chunk)
                downloaded += len(chunk)
                if total > 0:
                    pct = int(downloaded * 100 / total)
                    if pct >= last_pct + 10:
                        last_pct = pct
                        emit(f"Загрузка FFmpeg: {pct}% ({downloaded // (1024 * 1024)} МБ)")

        try:
            sha_req = urllib.request.Request(
                FFMPEG_WIN_SHA256_URL,
                headers={"User-Agent": "IntroPrepender/1.0"},
            )
            with urllib.request.urlopen(sha_req, timeout=20) as sha_resp:
                expected_sha = sha_resp.read().decode("utf-8", errors="ignore").strip().split()[0].lower()
            if len(expected_sha) == 64:
                h = hashlib.sha256()
                with open(zip_path, "rb") as f:
                    for block in iter(lambda: f.read(1024 * 1024), b""):
                        h.update(block)
                if h.hexdigest().lower() != expected_sha:
                    raise RuntimeError("Контрольная сумма SHA-256 архива FFmpeg не совпала.")
                emit("Контрольная сумма SHA-256 подтверждена.")
        except RuntimeError:
            raise
        except Exception:
            emit("Не удалось проверить SHA-256 (продолжаем распаковку).")

        emit("Распаковка ffmpeg.exe и ffprobe.exe...")
        extracted: dict[str, Path] = {}
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.namelist():
                lower = member.lower()
                if lower.endswith("/ffmpeg.exe") or lower == "ffmpeg.exe":
                    out_file = target_dir / "ffmpeg.exe"
                    with zf.open(member) as src_f, open(out_file, "wb") as dst_f:
                        shutil.copyfileobj(src_f, dst_f)
                    extracted["ffmpeg"] = out_file
                elif lower.endswith("/ffprobe.exe") or lower == "ffprobe.exe":
                    out_file = target_dir / "ffprobe.exe"
                    with zf.open(member) as src_f, open(out_file, "wb") as dst_f:
                        shutil.copyfileobj(src_f, dst_f)
                    extracted["ffprobe"] = out_file

        if "ffmpeg" not in extracted or "ffprobe" not in extracted:
            raise RuntimeError("В скачанном архиве не найдены ffmpeg.exe и ffprobe.exe.")

        emit(f"FFmpeg установлен в {target_dir}")
        return extracted["ffmpeg"], extracted["ffprobe"]


@dataclass
class AudioTrackInfo:
    codec: str = ""
    sample_rate: int = 48000
    channels: int = 2


@dataclass
class MediaInfo:
    video_codec: str
    width: int
    height: int
    pix_fmt: str
    fps_num: int
    fps_den: int
    time_base: str = "1/15360"
    sar: str = "1:1"
    profile: str = ""
    audio_tracks: List[AudioTrackInfo] = field(default_factory=list)
    duration: float = 0.0

    @property
    def has_audio(self) -> bool:
        return len(self.audio_tracks) > 0

    @property
    def audio_track_count(self) -> int:
        return len(self.audio_tracks)

    @property
    def audio_codec(self) -> str:
        return self.audio_tracks[0].codec if self.audio_tracks else ""

    @property
    def audio_sample_rate(self) -> int:
        return self.audio_tracks[0].sample_rate if self.audio_tracks else 48000

    @property
    def audio_channels(self) -> int:
        return self.audio_tracks[0].channels if self.audio_tracks else 2

    @property
    def fps_float(self) -> float:
        return self.fps_num / self.fps_den if self.fps_den else 30.0

    @property
    def fps_str(self) -> str:
        return f"{self.fps_num}/{self.fps_den}" if self.fps_den else "30/1"

    @property
    def timescale(self) -> Optional[int]:
        parts = self.time_base.split("/")
        if len(parts) == 2 and parts[0] == "1":
            try:
                val = int(parts[1])
                if 100 <= val <= 1000000:
                    return val
            except ValueError:
                pass
        return None

    def signature(self) -> str:
        if self.has_audio:
            audio_sig = "+".join(
                f"{t.codec}-{t.sample_rate}-{t.channels}" for t in self.audio_tracks
            )
        else:
            audio_sig = "noaudio"
        prof_sig = self.profile.lower().replace(" ", "_") or "any"
        return (
            f"{self.video_codec}_{prof_sig}_{self.width}x{self.height}_{self.pix_fmt}_"
            f"{self.fps_num}-{self.fps_den}_tb{self.timescale or 0}_{self.sar}_{audio_sig}"
        )


def _parse_fps(raw: str) -> Tuple[int, int]:
    if not raw or raw == "0/0":
        return (30, 1)
    try:
        frac = Fraction(raw).limit_denominator(10000)
        if frac.numerator <= 0 or frac.denominator <= 0:
            return (30, 1)
        return (frac.numerator, frac.denominator)
    except Exception:
        return (30, 1)


def _normalize_sar(raw: Optional[str]) -> str:
    if not raw or raw in {"0:1", "N/A"}:
        return "1:1"
    return raw


def _map_h264_profile(profile_name: str) -> Optional[str]:
    mapping = {
        "constrained baseline": "baseline",
        "baseline": "baseline",
        "main": "main",
        "high": "high",
        "high 10": "high10",
        "high 4:2:2": "high422",
        "high 4:4:4 predictive": "high444",
    }
    return mapping.get(profile_name.strip().lower())


def _probe_duration_via_packets(video_path: Path, ffprobe_bin: str) -> float:
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "packet=pts_time",
        "-of",
        "csv=p=0",
        str(video_path),
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=_subprocess_flags(low_priority=False),
    )
    if res.returncode != 0:
        return 0.0
    max_pts = 0.0
    for line in res.stdout.splitlines():
        try:
            t = float(line.strip())
            if t > max_pts:
                max_pts = t
        except ValueError:
            continue
    return max_pts


def probe_video(video_path: Path, ffprobe_bin: str) -> MediaInfo:
    """Inspect all video and audio stream parameters via ffprobe."""
    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_streams",
        "-show_format",
        str(video_path),
    ]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=_subprocess_flags(low_priority=False),
    )
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe error: {res.stderr.strip()}")

    data = json.loads(res.stdout or "{}")
    streams = data.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if not v_stream:
        raise RuntimeError(f"В файле не найдена видеодорожка: {video_path.name}")

    a_streams = [s for s in streams if s.get("codec_type") == "audio"]
    audio_tracks = [
        AudioTrackInfo(
            codec=str(a.get("codec_name", "")).lower(),
            sample_rate=int(a.get("sample_rate") or 48000),
            channels=int(a.get("channels") or 2),
        )
        for a in a_streams
    ]

    fps_raw = v_stream.get("avg_frame_rate") or v_stream.get("r_frame_rate") or "30/1"
    fps_num, fps_den = _parse_fps(fps_raw)

    duration = 0.0
    try:
        duration = float(data.get("format", {}).get("duration") or v_stream.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0

    if duration <= 0.0:
        duration = _probe_duration_via_packets(video_path, ffprobe_bin)

    return MediaInfo(
        video_codec=str(v_stream.get("codec_name", "")).lower(),
        width=int(v_stream.get("width", 1920)),
        height=int(v_stream.get("height", 1080)),
        pix_fmt=str(v_stream.get("pix_fmt", "yuv420p")),
        fps_num=fps_num,
        fps_den=fps_den,
        time_base=str(v_stream.get("time_base") or "1/15360"),
        sar=_normalize_sar(v_stream.get("sample_aspect_ratio")),
        profile=str(v_stream.get("profile") or ""),
        audio_tracks=audio_tracks,
        duration=duration,
    )


def streams_directly_compatible(intro: MediaInfo, main: MediaInfo) -> bool:
    """Return True only when concat -c copy into MP4 is strictly safe."""
    if main.video_codec not in MP4_SAFE_VIDEO_CODECS:
        return False
    if intro.video_codec != main.video_codec:
        return False
    if intro.width != main.width or intro.height != main.height:
        return False
    if intro.pix_fmt != main.pix_fmt:
        return False
    if abs(intro.fps_float - main.fps_float) > 0.05:
        return False
    if intro.time_base != main.time_base:
        return False
    if intro.sar != main.sar:
        return False
    if intro.profile and main.profile and intro.profile != main.profile:
        return False
    if intro.audio_track_count != main.audio_track_count:
        return False
    for a_in, a_main in zip(intro.audio_tracks, main.audio_tracks):
        if a_main.codec not in MP4_SAFE_AUDIO_CODECS:
            return False
        if (
            a_in.codec != a_main.codec
            or a_in.sample_rate != a_main.sample_rate
            or a_in.channels != a_main.channels
        ):
            return False
    return True


def _can_use_smart_intro_copy(main_path: Path, main_info: MediaInfo) -> bool:
    """Allow normalizing ONLY the short intro for MP4/MOV/M4V — including multi-track OBS!"""
    if main_path.suffix.lower() not in {".mp4", ".mov", ".m4v"}:
        return False
    if main_info.video_codec not in MP4_SAFE_VIDEO_CODECS:
        return False
    if any(t.codec not in MP4_SAFE_AUDIO_CODECS for t in main_info.audio_tracks):
        return False
    return True


def _encoder_for_video_codec(codec: str) -> Optional[str]:
    return {"h264": "libx264", "hevc": "libx265", "h265": "libx265"}.get(codec.lower())


def _encoder_for_audio_codec(codec: str) -> Optional[str]:
    return {"aac": "aac", "mp3": "libmp3lame"}.get(codec.lower())


def _run_ffmpeg_cancellable(
    cmd: List[str],
    total_duration: float = 0.0,
    progress_cb: Optional[ProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Tuple[bool, str]:
    """Run ffmpeg at Below-Normal priority with instant non-blocking cancel watcher & progress."""
    if cancel_event is not None and cancel_event.is_set():
        raise ProcessingCancelledError("Операция отменена пользователем.")

    full_cmd = [cmd[0], "-progress", "pipe:1", "-nostats", *cmd[1:]]
    proc = subprocess.Popen(
        full_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=_subprocess_flags(low_priority=True),
    )

    with _ACTIVE_PROCS_LOCK:
        _ACTIVE_PROCS.add(proc)

    done_event = threading.Event()
    stderr_chunks: List[str] = []

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            stderr_chunks.append(line)

    def _watch_cancel() -> None:
        if cancel_event is None:
            return
        while not done_event.is_set():
            if cancel_event.wait(timeout=0.15):
                if proc.poll() is None:
                    try:
                        proc.terminate()
                        proc.wait(timeout=1.5)
                    except subprocess.TimeoutExpired:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                    except Exception:
                        pass
                return

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    cancel_thread = threading.Thread(target=_watch_cancel, daemon=True)
    stderr_thread.start()
    cancel_thread.start()

    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            if cancel_event is not None and cancel_event.is_set():
                break
            line = raw_line.strip()
            if progress_cb and total_duration > 0 and line.startswith("out_time_us="):
                val = line.split("=", 1)[1]
                if val.isdigit():
                    sec = int(val) / 1_000_000.0
                    pct = min(99.0, max(0.0, (sec / total_duration) * 100.0))
                    progress_cb(pct)

        rc = proc.wait()
        stderr_thread.join(timeout=2.0)
        if cancel_event is not None and cancel_event.is_set():
            raise ProcessingCancelledError("Операция отменена пользователем.")
        if rc == 0 and progress_cb:
            progress_cb(100.0)
        return (rc == 0, "".join(stderr_chunks).strip())
    except ProcessingCancelledError:
        raise
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        raise
    finally:
        done_event.set()
        cancel_thread.join(timeout=1.0)
        with _ACTIVE_PROCS_LOCK:
            _ACTIVE_PROCS.discard(proc)


def _escape_concat_path(path: Path) -> str:
    return str(path.resolve()).replace("\\", "/").replace("'", "'\\''")


def _concat_copy(
    ffmpeg_bin: str,
    intro_path: Path,
    main_path: Path,
    temp_out: Path,
    total_duration: float,
    progress_cb: Optional[ProgressCallback],
    cancel_event: Optional[threading.Event],
) -> Tuple[bool, str]:
    with tempfile.NamedTemporaryFile(mode="w", suffix=".txt", encoding="utf-8", delete=False) as tf:
        list_file = Path(tf.name)
        tf.write(f"file '{_escape_concat_path(intro_path)}'\n")
        tf.write(f"file '{_escape_concat_path(main_path)}'\n")

    try:
        cmd = [
            ffmpeg_bin,
            "-y",
            "-v",
            "error",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(list_file),
            "-map",
            "0:v:0",
            "-map",
            "0:a?",
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(temp_out),
        ]
        return _run_ffmpeg_cancellable(cmd, total_duration, progress_cb, cancel_event)
    finally:
        try:
            list_file.unlink(missing_ok=True)
        except OSError:
            pass


def _normalize_intro_for_target(
    ffmpeg_bin: str,
    intro_path: Path,
    intro_info: MediaInfo,
    main_info: MediaInfo,
    cache_dir: Path,
    cancel_event: Optional[threading.Event],
) -> Optional[Path]:
    """Re-encode ONLY the short intro to match main video's video & ALL audio tracks (OBS multi-track!)."""
    v_enc = _encoder_for_video_codec(main_info.video_codec)
    if not v_enc:
        return None
    for track in main_info.audio_tracks:
        if not _encoder_for_audio_codec(track.codec):
            return None

    stat = intro_path.stat()
    key_raw = f"{intro_path.resolve()}|{stat.st_size}|{stat.st_mtime_ns}|{main_info.signature()}"
    cache_key = hashlib.sha256(key_raw.encode("utf-8")).hexdigest()[:16]
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached_path = cache_dir / f"intro_{cache_key}.mp4"
    if cached_path.is_file() and cached_path.stat().st_size > 0:
        return cached_path

    vf = (
        f"scale={main_info.width}:{main_info.height}:force_original_aspect_ratio=decrease,"
        f"pad={main_info.width}:{main_info.height}:(ow-iw)/2:(oh-ih)/2:black,"
        f"setsar=1,fps={main_info.fps_str},format={main_info.pix_fmt}"
    )

    tmp_cached = cache_dir / f"intro_{cache_key}.tmp.mp4"
    cmd = [ffmpeg_bin, "-y", "-v", "error", "-i", str(intro_path)]
    maps = ["-map", "0:v:0"]
    audio_enc_args: List[str] = []
    need_shortest = False
    next_input_idx = 1

    if main_info.audio_track_count == 0:
        audio_enc_args = ["-an"]
    else:
        for idx, target_track in enumerate(main_info.audio_tracks):
            a_enc = _encoder_for_audio_codec(target_track.codec)
            assert a_enc is not None
            if idx < intro_info.audio_track_count:
                maps += ["-map", f"0:a:{idx}"]
            else:
                # Synthesize matching silence for extra OBS tracks (e.g. game/Discord track)
                layout = "mono" if target_track.channels == 1 else "stereo"
                cmd += [
                    "-f",
                    "lavfi",
                    "-i",
                    f"anullsrc=channel_layout={layout}:sample_rate={target_track.sample_rate}" + (f":d={intro_info.duration:.3f}" if intro_info.duration > 0 else ""),
                ]
                maps += ["-map", f"{next_input_idx}:a:0"]
                next_input_idx += 1
                need_shortest = True

            audio_enc_args += [
                f"-c:a:{idx}",
                a_enc,
                f"-ar:a:{idx}",
                str(target_track.sample_rate),
                f"-ac:a:{idx}",
                str(target_track.channels),
                f"-b:a:{idx}",
                "192k",
            ]

    cmd += maps
    if need_shortest:
        cmd += ["-shortest"]

    cmd += [
        "-vf",
        vf,
        "-c:v",
        v_enc,
        "-preset",
        "veryfast",
        "-crf",
        "18",
        "-threads",
        _cpu_thread_limit(),
        "-pix_fmt",
        main_info.pix_fmt,
    ]
    if v_enc == "libx264":
        mapped_profile = _map_h264_profile(main_info.profile)
        if mapped_profile:
            cmd += ["-profile:v", mapped_profile]
    if main_info.timescale:
        cmd += ["-video_track_timescale", str(main_info.timescale)]

    cmd += audio_enc_args
    cmd += ["-movflags", "+faststart", str(tmp_cached)]

    ok, _ = _run_ffmpeg_cancellable(cmd, total_duration=0.0, progress_cb=None, cancel_event=cancel_event)
    if ok and tmp_cached.is_file() and tmp_cached.stat().st_size > 0:
        os.replace(tmp_cached, cached_path)
        prune_cache(cache_dir, max_files=10)
        return cached_path
    tmp_cached.unlink(missing_ok=True)
    return None


def _build_reencode_cmd(
    ffmpeg_bin: str,
    intro_path: Path,
    main_path: Path,
    intro_info: MediaInfo,
    main_info: MediaInfo,
    temp_out: Path,
    video_encoder: str,
) -> List[str]:
    w, h = main_info.width, main_info.height
    fps = main_info.fps_str
    track_count = max(main_info.audio_track_count, 1 if intro_info.has_audio else 0)

    v_filter_0 = (
        f"[0:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,fps={fps},format=yuv420p[v0]"
    )
    v_filter_1 = (
        f"[1:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2:black,setsar=1,fps={fps},format=yuv420p[v1]"
    )

    inputs = ["-i", str(intro_path), "-i", str(main_path)]
    filters = [v_filter_0, v_filter_1]

    if track_count > 0:
        intro_audio_labels: List[str] = []
        main_audio_labels: List[str] = []
        out_audio_labels: List[str] = []

        for idx in range(track_count):
            ref_track = (
                main_info.audio_tracks[idx]
                if idx < main_info.audio_track_count
                else intro_info.audio_tracks[0]
            )
            sr = ref_track.sample_rate or 48000
            layout = "mono" if ref_track.channels == 1 else "stereo"

            if idx < intro_info.audio_track_count:
                filters.append(f"[0:a:{idx}]aformat=sample_rates={sr}:channel_layouts={layout}[a0_{idx}]")
            else:
                if intro_info.duration <= 0.0:
                    raise RuntimeError(
                        f"Не удалось определить длительность интро ({intro_path.name}) для синтеза тишины."
                    )
                filters.append(
                    f"anullsrc=channel_layout={layout}:sample_rate={sr},atrim=duration={intro_info.duration:.3f}[a0_{idx}]"
                )
            intro_audio_labels.append(f"[a0_{idx}]")

            if idx < main_info.audio_track_count:
                filters.append(f"[1:a:{idx}]aformat=sample_rates={sr}:channel_layouts={layout}[a1_{idx}]")
            else:
                if main_info.duration <= 0.0:
                    raise RuntimeError(
                        f"Не удалось определить длительность ролика ({main_path.name}) для синтеза тишины."
                    )
                filters.append(
                    f"anullsrc=channel_layout={layout}:sample_rate={sr},atrim=duration={main_info.duration:.3f}[a1_{idx}]"
                )
            main_audio_labels.append(f"[a1_{idx}]")
            out_audio_labels.append(f"[aout_{idx}]")

        concat_inputs = "[v0]" + "".join(intro_audio_labels) + "[v1]" + "".join(main_audio_labels)
        concat_outputs = "[v]" + "".join(out_audio_labels)
        filters.append(f"{concat_inputs}concat=n=2:v=1:a={track_count}{concat_outputs}")

        maps = ["-map", "[v]"]
        for lbl in out_audio_labels:
            maps += ["-map", lbl]
        audio_args = ["-c:a", "aac", "-b:a", "192k"]
    else:
        filters.append("[v0][v1]concat=n=2:v=1:a=0[v]")
        maps = ["-map", "[v]"]
        audio_args = ["-an"]

    return [
        ffmpeg_bin,
        "-y",
        "-v",
        "error",
        *inputs,
        "-filter_complex",
        ";".join(filters),
        *maps,
        *_gpu_encoder_args(video_encoder),
        "-pix_fmt",
        "yuv420p",
        *audio_args,
        "-movflags",
        "+faststart",
        str(temp_out),
    ]


def _concat_reencode_fallback(
    ffmpeg_bin: str,
    intro_path: Path,
    main_path: Path,
    intro_info: MediaInfo,
    main_info: MediaInfo,
    temp_out: Path,
    total_duration: float,
    progress_cb: Optional[ProgressCallback],
    cancel_event: Optional[threading.Event],
    emit: LogCallback,
) -> Tuple[bool, str, str]:
    """Universal concat filter with verified GPU acceleration and automatic CPU fallback."""
    gpu_enc = detect_gpu_h264_encoder(ffmpeg_bin)
    if gpu_enc:
        emit(f"[{main_path.name}] Пробуем аппаратное ускорение GPU ({gpu_enc})...")
        cmd_gpu = _build_reencode_cmd(
            ffmpeg_bin, intro_path, main_path, intro_info, main_info, temp_out, gpu_enc
        )
        ok, err = _run_ffmpeg_cancellable(cmd_gpu, total_duration, progress_cb, cancel_event)
        if ok and temp_out.is_file() and temp_out.stat().st_size > 0:
            return True, "", f"gpu_reencode:{gpu_enc}"
        emit(f"[{main_path.name}] GPU ({gpu_enc}) не подошёл ({err[:100]}), переключаемся на CPU (libx264)...")
        temp_out.unlink(missing_ok=True)

    cmd_cpu = _build_reencode_cmd(
        ffmpeg_bin, intro_path, main_path, intro_info, main_info, temp_out, "libx264"
    )
    ok, err = _run_ffmpeg_cancellable(cmd_cpu, total_duration, progress_cb, cancel_event)
    return ok, err, "full_reencode"


def resolve_output_path(source_path: Path, output_folder: Path) -> Path:
    output_folder.mkdir(parents=True, exist_ok=True)
    stem = source_path.stem
    candidate = output_folder / f"{stem}.mp4"
    counter = 1
    while candidate.exists():
        candidate = output_folder / f"{stem}_{counter}.mp4"
        counter += 1
    return candidate


def check_disk_space(intro_path: Path, main_path: Path, output_folder: Path) -> None:
    output_folder.mkdir(parents=True, exist_ok=True)
    needed = int((intro_path.stat().st_size + main_path.stat().st_size) * 1.15) + 50 * 1024 * 1024
    free = shutil.disk_usage(output_folder).free
    if free < needed:
        need_mb = needed / (1024 * 1024)
        free_mb = free / (1024 * 1024)
        raise RuntimeError(
            f"Недостаточно места на диске для сохранения: требуется ~{need_mb:.0f} МБ, свободно {free_mb:.0f} МБ."
        )


def prepend_intro(
    intro_path: Path,
    main_path: Path,
    output_folder: Path,
    cache_dir: Path,
    log: Optional[LogCallback] = None,
    progress_cb: Optional[ProgressCallback] = None,
    cancel_event: Optional[threading.Event] = None,
) -> Tuple[Path, str]:
    """Prepend intro_path to main_path using the fastest safe, low-impact strategy."""
    emit = log or (lambda _msg: None)
    ffmpeg_bin = find_binary("ffmpeg")
    ffprobe_bin = find_binary("ffprobe")
    if not ffmpeg_bin or not ffprobe_bin:
        raise RuntimeError(
            "Не найден ffmpeg или ffprobe. Запустите build_exe.bat или разрешите автозагрузку FFmpeg при запуске."
        )

    check_disk_space(intro_path, main_path, output_folder)

    intro_info = probe_video(intro_path, ffprobe_bin)
    main_info = probe_video(main_path, ffprobe_bin)
    total_duration = max(0.1, intro_info.duration + main_info.duration)

    final_output = resolve_output_path(main_path, output_folder)
    temp_output = output_folder / f".{final_output.stem}.processing.mp4"

    try:
        # Tier 1: Strictly compatible direct stream copy
        if streams_directly_compatible(intro_info, main_info):
            emit(f"[{main_path.name}] Параметры полностью совпадают — быстрая склейка без перекодирования...")
            ok, err = _concat_copy(
                ffmpeg_bin, intro_path, main_path, temp_output, total_duration, progress_cb, cancel_event
            )
            if ok and temp_output.is_file() and temp_output.stat().st_size > 0:
                os.replace(temp_output, final_output)
                return final_output, "fast_copy"
            emit(f"[{main_path.name}] Быстрая склейка не подошла ({err[:120]}), переходим дальше...")
            temp_output.unlink(missing_ok=True)

        # Tier 1.5: Normalize ONLY the short intro (matching profile, timescale & ALL OBS audio tracks) + copy
        if _can_use_smart_intro_copy(main_path, main_info):
            tracks_note = (
                f", аудиодорожек: {main_info.audio_track_count}"
                if main_info.audio_track_count > 1
                else ""
            )
            emit(
                f"[{main_path.name}] Подгоняем короткое интро под профиль ролика "
                f"(кэш{tracks_note}) и склеиваем без перекодирования..."
            )
            normalized_intro = _normalize_intro_for_target(
                ffmpeg_bin, intro_path, intro_info, main_info, cache_dir, cancel_event
            )
            if normalized_intro:
                ok, err = _concat_copy(
                    ffmpeg_bin,
                    normalized_intro,
                    main_path,
                    temp_output,
                    total_duration,
                    progress_cb,
                    cancel_event,
                )
                if ok and temp_output.is_file() and temp_output.stat().st_size > 0:
                    os.replace(temp_output, final_output)
                    return final_output, "smart_intro_copy"
                emit(f"[{main_path.name}] Копирование после подгонки не удалось, запускаем полную сборку...")
                temp_output.unlink(missing_ok=True)

        # Tier 2: Universal full re-encode fallback (GPU if verified, else low-priority CPU)
        track_note = (
            f", дорожек аудио: {main_info.audio_track_count}"
            if main_info.audio_track_count > 1
            else ""
        )
        emit(f"[{main_path.name}] Полная пересборка (H.264/AAC{track_note})...")
        ok, err, mode = _concat_reencode_fallback(
            ffmpeg_bin,
            intro_path,
            main_path,
            intro_info,
            main_info,
            temp_output,
            total_duration,
            progress_cb,
            cancel_event,
            emit,
        )
        if ok and temp_output.is_file() and temp_output.stat().st_size > 0:
            os.replace(temp_output, final_output)
            return final_output, mode

        raise RuntimeError(f"FFmpeg не смог склеить файл: {err}")
    except Exception:
        temp_output.unlink(missing_ok=True)
        raise

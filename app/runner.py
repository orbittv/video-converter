from __future__ import annotations

import collections
import dataclasses
import os
import re
import subprocess
import tempfile
import threading
import time
from typing import Callable, Optional

from .logger import get_logger
from .models import (
    ConversionOptions,
    JobProgress,
    JobResult,
    MediaInfo,
)
from .presets import ConversionPlan, FFmpegPass, build_conversion_plan
from .probe import find_ffmpeg, probe_media
from .utils import (
    build_unique_output_path,
    check_directory_writable,
    retry_remove_file,
    subprocess_no_window_flags,
)

ProgressCallback = Callable[[JobProgress], None]
LogCallback = Callable[[str], None]

_SPEED_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)x")
_LOG = get_logger("runner")


def _parse_out_time_str(raw: str) -> Optional[float]:
    parts = raw.strip().split(":")
    if len(parts) != 3:
        return None
    try:
        return float(parts[0]) * 3600.0 + float(parts[1]) * 60.0 + float(parts[2])
    except ValueError:
        return None


def _plan_uses_hw_encoder(plan: ConversionPlan) -> bool:
    hw_names = {"h264_nvenc", "hevc_nvenc", "h264_amf", "hevc_amf", "h264_qsv", "hevc_qsv"}
    for p in plan.passes:
        if any(tok in hw_names for tok in p.cmd):
            return True
    return False


class FFmpegRunner:
    """Leak-free, cancellable FFmpeg runner with GPU->CPU fallback and throttled telemetry."""

    PROGRESS_THROTTLE_SEC = 0.06

    def __init__(self, max_log_lines: int = 250) -> None:
        self._max_log_lines = max_log_lines
        self._lock = threading.Lock()
        self._active_proc: Optional[subprocess.Popen[str]] = None
        self._cancel_event = threading.Event()

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def reset_cancel(self) -> None:
        self._cancel_event.clear()

    def cancel(self) -> None:
        """Immediately stop any running ffmpeg subprocess without leaving orphan processes."""
        self._cancel_event.set()
        with self._lock:
            proc = self._active_proc
        self._terminate_process(proc)

    @staticmethod
    def _terminate_process(proc: Optional[subprocess.Popen[str]]) -> None:
        if proc is None:
            return
        try:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass
        except OSError:
            pass

    def run_single(
        self,
        item_id: str,
        input_path: str,
        options: ConversionOptions,
        media: Optional[MediaInfo] = None,
        reserved_output_paths: Optional[set[str]] = None,
        on_progress: Optional[ProgressCallback] = None,
        on_log: Optional[LogCallback] = None,
    ) -> JobResult:
        started_at = time.monotonic()
        log_ring: collections.deque[str] = collections.deque(maxlen=self._max_log_lines)

        def emit_log(line: str) -> None:
            log_ring.append(line)
            if on_log:
                on_log(line)

        if self._cancel_event.is_set():
            return JobResult(item_id=item_id, success=False, cancelled=True)

        ffmpeg_bin = find_ffmpeg()
        if not ffmpeg_bin:
            return JobResult(
                item_id=item_id,
                success=False,
                error_message="FFmpeg не найден в системе. Убедитесь, что ffmpeg добавлен в PATH.",
            )

        if not os.path.isfile(input_path):
            return JobResult(
                item_id=item_id,
                success=False,
                error_message=f"Исходный файл не найден:\n{input_path}",
            )

        input_size = 0
        try:
            input_size = os.path.getsize(input_path)
        except OSError:
            pass

        if media is None or media.error is not None:
            media = probe_media(input_path)

        target_dir = options.output_dir or os.path.dirname(input_path)
        writable, write_err = check_directory_writable(target_dir)
        if not writable:
            return JobResult(
                item_id=item_id,
                success=False,
                input_size_bytes=input_size,
                error_message=write_err or "Папка назначения недоступна для записи.",
            )

        suffix = self._suggest_suffix(options)
        output_path = build_unique_output_path(
            input_path=input_path,
            target_ext=options.target_format,
            output_dir=options.output_dir,
            suffix=suffix,
            reserved_paths=reserved_output_paths,
        )
        if reserved_output_paths is not None:
            reserved_output_paths.add(output_path)

        output_created_by_us = not os.path.exists(output_path)
        used_cpu_fallback = False

        try:
            with tempfile.TemporaryDirectory(prefix="vidconv_", ignore_cleanup_errors=True) as temp_dir:
                try:
                    plan: ConversionPlan = build_conversion_plan(
                        ffmpeg_bin=ffmpeg_bin,
                        input_path=input_path,
                        output_path=output_path,
                        options=options,
                        media=media,
                        temp_dir=temp_dir,
                    )
                except ValueError as exc:
                    return JobResult(
                        item_id=item_id,
                        success=False,
                        input_size_bytes=input_size,
                        error_message=str(exc),
                    )

                for w in plan.warnings:
                    emit_log(f"[Предупреждение] {w}")

                rc = self._run_plan(
                    item_id=item_id,
                    plan=plan,
                    on_progress=on_progress,
                    emit_log=emit_log,
                )

                # Automatic transparent GPU -> CPU fallback if hardware encoder rejected stream/session
                if (
                    rc != 0
                    and not self._cancel_event.is_set()
                    and _plan_uses_hw_encoder(plan)
                ):
                    _LOG.warning("Hardware encoder failed (rc=%s) for %s; falling back to CPU", rc, input_path)
                    emit_log("[Авто-возврат] Кодировщик GPU вернул ошибку — автоматический повтор на CPU...")
                    if output_created_by_us:
                        retry_remove_file(output_path)

                    cpu_options = dataclasses.replace(
                        options,
                        use_gpu=False,
                        gpu_encoder=None,
                        gpu_hevc_encoder=None,
                    )
                    cpu_plan = build_conversion_plan(
                        ffmpeg_bin=ffmpeg_bin,
                        input_path=input_path,
                        output_path=output_path,
                        options=cpu_options,
                        media=media,
                        temp_dir=temp_dir,
                    )
                    used_cpu_fallback = True
                    rc = self._run_plan(
                        item_id=item_id,
                        plan=cpu_plan,
                        on_progress=on_progress,
                        emit_log=emit_log,
                    )

                if self._cancel_event.is_set():
                    if output_created_by_us:
                        retry_remove_file(output_path)
                    return JobResult(
                        item_id=item_id,
                        success=False,
                        cancelled=True,
                        input_size_bytes=input_size,
                        elapsed_seconds=time.monotonic() - started_at,
                        log_tail=list(log_ring),
                    )

                if rc != 0:
                    if output_created_by_us:
                        retry_remove_file(output_path)
                    error_summary = self._extract_error_summary(log_ring)
                    _LOG.error("FFmpeg failed for %s: %s", input_path, error_summary)
                    return JobResult(
                        item_id=item_id,
                        success=False,
                        used_cpu_fallback=used_cpu_fallback,
                        input_size_bytes=input_size,
                        elapsed_seconds=time.monotonic() - started_at,
                        error_message=error_summary,
                        log_tail=list(log_ring),
                    )

            output_size = os.path.getsize(output_path) if os.path.exists(output_path) else 0
            if on_progress:
                on_progress(JobProgress(item_id=item_id, fraction=1.0, eta_seconds=0.0, stage_label="Готово"))

            return JobResult(
                item_id=item_id,
                success=True,
                used_cpu_fallback=used_cpu_fallback,
                output_path=output_path,
                input_size_bytes=input_size,
                output_size_bytes=output_size,
                elapsed_seconds=time.monotonic() - started_at,
                log_tail=list(log_ring),
            )
        except Exception as exc:
            _LOG.exception("Unexpected error in run_single for %s", input_path)
            if output_created_by_us:
                retry_remove_file(output_path)
            if self._cancel_event.is_set():
                return JobResult(
                    item_id=item_id,
                    success=False,
                    cancelled=True,
                    input_size_bytes=input_size,
                    elapsed_seconds=time.monotonic() - started_at,
                    log_tail=list(log_ring),
                )
            return JobResult(
                item_id=item_id,
                success=False,
                input_size_bytes=input_size,
                elapsed_seconds=time.monotonic() - started_at,
                error_message=str(exc),
                log_tail=list(log_ring),
            )

    def _run_plan(
        self,
        item_id: str,
        plan: ConversionPlan,
        on_progress: Optional[ProgressCallback],
        emit_log: LogCallback,
    ) -> int:
        for pass_spec in plan.passes:
            if self._cancel_event.is_set():
                return -1
            rc = self._execute_pass(
                item_id=item_id,
                pass_spec=pass_spec,
                expected_duration=plan.expected_duration,
                on_progress=on_progress,
                emit_log=emit_log,
            )
            if self._cancel_event.is_set() or rc != 0:
                return rc if rc != 0 else -1
        return 0

    def _execute_pass(
        self,
        item_id: str,
        pass_spec: FFmpegPass,
        expected_duration: float,
        on_progress: Optional[ProgressCallback],
        emit_log: LogCallback,
    ) -> int:
        emit_log(f">>> {pass_spec.stage_label or 'FFmpeg'}")
        emit_log(" ".join(pass_spec.cmd))

        proc = subprocess.Popen(
            pass_spec.cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=subprocess_no_window_flags(),
        )

        # Atomic check-and-set to eliminate Popen vs cancel() race window
        with self._lock:
            if self._cancel_event.is_set():
                abort_now = True
            else:
                self._active_proc = proc
                abort_now = False

        if abort_now:
            self._terminate_process(proc)

        def _drain_stderr() -> None:
            if proc.stderr is None:
                return
            try:
                for raw_line in proc.stderr:
                    line = raw_line.rstrip("\r\n")
                    if line:
                        emit_log(line)
            except Exception:
                pass

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        pass_started = time.monotonic()
        last_progress_emit = 0.0
        current_speed: Optional[float] = None
        current_out_sec: float = 0.0
        span = max(0.001, pass_spec.progress_end - pass_spec.progress_start)

        try:
            if on_progress and not abort_now:
                on_progress(
                    JobProgress(
                        item_id=item_id,
                        fraction=pass_spec.progress_start,
                        stage_label=pass_spec.stage_label,
                    )
                )

            if proc.stdout is not None and not abort_now:
                for raw_line in proc.stdout:
                    if self._cancel_event.is_set():
                        self._terminate_process(proc)
                        break

                    line = raw_line.strip()
                    if "=" not in line:
                        continue
                    key, val = line.split("=", 1)

                    if key == "out_time_us":
                        try:
                            us = int(val)
                            if us >= 0:
                                current_out_sec = us / 1_000_000.0
                        except ValueError:
                            pass
                    elif key == "out_time" and current_out_sec <= 0:
                        parsed = _parse_out_time_str(val)
                        if parsed is not None:
                            current_out_sec = parsed
                    elif key == "speed":
                        m = _SPEED_RE.search(val)
                        if m:
                            try:
                                spd = float(m.group(1))
                                if spd > 0:
                                    current_speed = spd
                            except ValueError:
                                pass
                    elif key == "progress":
                        now = time.monotonic()
                        is_end = val == "end"
                        if not is_end and (now - last_progress_emit) < self.PROGRESS_THROTTLE_SEC:
                            continue
                        last_progress_emit = now

                        local_frac = 0.0
                        eta_sec: Optional[float] = None
                        if is_end:
                            local_frac = 1.0
                            eta_sec = 0.0 if pass_spec.progress_end >= 0.999 else None
                        elif expected_duration > 0:
                            local_frac = max(0.0, min(0.995, current_out_sec / expected_duration))
                            remaining_media = max(0.0, expected_duration - current_out_sec)
                            if current_speed and current_speed > 0:
                                eta_sec = remaining_media / current_speed
                            elif local_frac > 0.03:
                                elapsed = now - pass_started
                                eta_sec = elapsed * (1.0 - local_frac) / local_frac

                        total_frac = pass_spec.progress_start + local_frac * span
                        if on_progress:
                            on_progress(
                                JobProgress(
                                    item_id=item_id,
                                    fraction=min(1.0, max(0.0, total_frac)),
                                    speed=current_speed,
                                    eta_seconds=eta_sec,
                                    stage_label=pass_spec.stage_label,
                                    out_time_sec=current_out_sec,
                                )
                            )

            rc = proc.wait()
        finally:
            stderr_thread.join(timeout=2.0)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            with self._lock:
                if self._active_proc is proc:
                    self._active_proc = None

        return rc

    @staticmethod
    def _suggest_suffix(options: ConversionOptions) -> str:
        if options.mode.value == "target_size":
            return f"_{options.target_size_mb:g}mb"
        if options.mode.value == "remux":
            return "_remux"
        if options.trim_start is not None or options.trim_end is not None:
            return "_trim"
        return ""

    @staticmethod
    def _extract_error_summary(log_ring: collections.deque[str]) -> str:
        lines = [ln for ln in log_ring if not ln.startswith(">>>")]
        priority = [
            ln for ln in lines
            if any(
                kw in ln.lower()
                for kw in (
                    "error", "invalid", "failed", "cannot", "unable",
                    "no such", "permission", "not divisible", "unsupported",
                )
            )
        ]
        selected = priority[-6:] if priority else lines[-8:]
        return "\n".join(selected) if selected else "Неизвестная ошибка FFmpeg"

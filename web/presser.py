#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
批量压制任务管理器与执行调度器 (presser.py)
"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any, Callable, Dict, List, Optional
import uuid

logger = logging.getLogger("presser")


def find_executable(name: str) -> str:
    """智能查找 ffmpeg / ffprobe 可执行程序路径"""
    env_key = f"{name.upper()}_PATH"
    if os.environ.get(env_key) and os.path.isfile(os.environ[env_key]):
        return os.environ[env_key]

    search_dirs: List[Path] = []

    # 1. PyInstaller 打包运行临时目录与可执行文件所在目录
    if getattr(sys, "frozen", False):
        search_dirs.append(Path(sys._MEIPASS))
        search_dirs.append(Path(sys.executable).resolve().parent)
        search_dirs.append(Path(sys.executable).resolve().parent / "bin")

    # 2. 当前工作目录与当前代码上级目录
    search_dirs.append(Path.cwd())
    search_dirs.append(Path.cwd() / "bin")
    search_dirs.append(Path(__file__).resolve().parent.parent)
    search_dirs.append(Path(__file__).resolve().parent.parent / "bin")

    # 3. 常见操作系统默认安装路径
    sys_name = platform.system()
    if sys_name == "Darwin":
        search_dirs.extend([
            Path("/opt/homebrew/bin"),
            Path("/usr/local/bin"),
            Path("/usr/bin"),
        ])
    elif sys_name == "Windows":
        search_dirs.extend([
            Path("C:/ffmpeg/bin"),
            Path("C:/Program Files/ffmpeg/bin"),
        ])
    else:
        search_dirs.extend([
            Path("/usr/local/bin"),
            Path("/usr/bin"),
        ])

    exe_names = [name]
    if sys_name == "Windows":
        exe_names.append(f"{name}.exe")

    for d in search_dirs:
        for en in exe_names:
            candidate = d / en
            if candidate.is_file():
                if sys_name != "Windows":
                    try:
                        os.chmod(candidate, 0o755)
                    except Exception:
                        pass
                if os.access(candidate, os.X_OK if sys_name != "Windows" else os.R_OK):
                    return str(candidate)

    # 4. 系统 PATH 环境变量查找
    found = shutil.which(name)
    if found:
        return found
    if sys_name == "Windows":
        found_win = shutil.which(f"{name}.exe")
        if found_win:
            return found_win

    return name


def _parse_frame_rate(rate_str: str) -> float:
    """将 ffprobe 返回的帧率分数字符串（如 25/1、24000/1001）解析为浮点数"""
    if not rate_str:
        return 0.0
    if "/" in rate_str:
        num, den = rate_str.split("/", 1)
        try:
            d = float(den)
            return float(num) / d if d > 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return float(rate_str)
    except ValueError:
        return 0.0


def _detect_timestamp_sync_fix(ffprobe_bin: str, video_path: Path) -> Dict[str, Any]:
    """
    探测视频/音频流是否存在 MP4 容器虚假 stts 跳空（常见于分段混流导致的音画逐渐漂移）。
    正常片源返回 mode='normal'，继续高速 -c:a copy；异常片源返回对应校准策略。
    """
    default_res: Dict[str, Any] = {"mode": "normal", "r_fps_expr": "", "v_gap": 0.0, "a_gap": 0.0}
    try:
        probe_cmd = [
            ffprobe_bin, "-v", "error",
            "-show_entries", "format=duration:stream=index,codec_type,codec_name,profile,r_frame_rate,nb_frames,sample_rate,duration",
            "-of", "json", str(video_path),
        ]
        res = subprocess.run(probe_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        if res.returncode != 0:
            return default_res
        info = json.loads(res.stdout.decode("utf-8", errors="ignore") or "{}")
    except Exception:
        return default_res

    streams = info.get("streams") or []
    fmt_dur = float((info.get("format") or {}).get("duration") or 0)
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if not v_stream or not a_stream:
        return default_res

    # 检查音频流：计算实际采样数对应的真实音频时长
    a_codec = (a_stream.get("codec_name") or "").lower()
    a_profile = (a_stream.get("profile") or "").upper()
    sr = int(a_stream.get("sample_rate") or 0)
    a_frames = int(a_stream.get("nb_frames") or 0)
    a_dur = float(a_stream.get("duration") or fmt_dur or 0)

    samples_per_pkt = 0
    if a_codec == "aac" and a_profile in ("LC", "MAIN", "LTP", ""):
        samples_per_pkt = 1024
    elif a_codec == "mp3":
        samples_per_pkt = 1152

    if samples_per_pkt <= 0 or sr <= 0 or a_frames <= 0 or a_dur <= 0:
        return default_res

    raw_a_dur = (a_frames * samples_per_pkt) / float(sr)
    a_gap = a_dur - raw_a_dur
    # 若差距不大（<=0.25s）或疑似非标准打包比例（如 >25% 偏差的 HE-AAC），不触发修改
    if a_gap <= 0.25 or a_gap >= a_dur * 0.25:
        return default_res

    # 检查视频流：计算按标称帧率连续播放时的真实时长
    v_dur = float(v_stream.get("duration") or fmt_dur or 0)
    v_frames = int(v_stream.get("nb_frames") or 0)
    r_fps_raw = (v_stream.get("r_frame_rate") or "").strip()
    r_fps = _parse_frame_rate(r_fps_raw)
    v_gap = 0.0
    if 1.0 <= r_fps <= 120.0 and v_frames > 0 and v_dur > 0:
        raw_v_dur = v_frames / r_fps
        v_gap = v_dur - raw_v_dur

    # 音画两侧被注入了完全一致的虚假跳空：双方同步恢复为连续时间线，确保音画+VTT三合一同步
    if v_gap > 0.25 and abs(v_gap - a_gap) <= 0.35 and v_gap < v_dur * 0.25:
        return {
            "mode": "normalize_both",
            "r_fps_expr": r_fps_raw if "/" in r_fps_raw else f"{r_fps:.6f}",
            "v_gap": v_gap,
            "a_gap": a_gap,
        }

    # 仅音频有离散采样缺失（真实 VFR 视频）：保留视频时间轴，给音频补齐静音间隙
    return {
        "mode": "pad_audio_silence",
        "r_fps_expr": "",
        "v_gap": v_gap,
        "a_gap": a_gap,
    }


def _build_ffmpeg_command(
    ffmpeg_bin: str,
    v_path: Path,
    tmp_out: Path,
    safe_sub_arg: str,
    force_style: str,
    encoder: str,
    bitrate: str,
    sync_fix: Dict[str, Any],
) -> List[str]:
    """根据编码器与时间戳探测结果组装 FFmpeg 压制命令"""
    sub_filter = f"subtitles='{safe_sub_arg}':force_style='{force_style}'"
    mode = sync_fix.get("mode", "normal")

    if mode == "normalize_both":
        vf = f"setpts=N/(({sync_fix['r_fps_expr']})*TB),{sub_filter}"
        video_sync_args = ["-fps_mode", "passthrough"]
        audio_args = ["-af", "asetpts=N/SR/TB", "-c:a", "aac", "-b:a", "96k"]
    elif mode == "pad_audio_silence":
        vf = sub_filter
        video_sync_args = []
        audio_args = ["-af", "aresample=async=1:first_pts=0", "-c:a", "aac", "-b:a", "96k"]
    else:
        vf = sub_filter
        video_sync_args = []
        audio_args = ["-c:a", "copy"]

    encode_args = ["-c:v", encoder, "-b:v", bitrate]
    if encoder == "libx264":
        encode_args.extend(["-preset", "veryfast"])

    return [
        ffmpeg_bin, "-y",
        "-i", str(v_path),
        "-vf", vf,
        *video_sync_args,
        *encode_args,
        *audio_args,
        str(tmp_out),
    ]


class TaskManager:
    _instance = None
    _lock = threading.Lock()

    def __new__(cls):
        with cls._lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._init_state()
            return cls._instance

    def _init_state(self):
        self.is_running = False
        self.cancel_requested = False
        self.task_id = ""
        self.start_time = 0.0
        self.end_time = 0.0
        self.settings: Dict[str, Any] = {}
        self.items: List[Dict[str, Any]] = []
        self.logs: List[Dict[str, str]] = []
        self.max_logs = 1000
        self.subscribers: List[asyncio.Queue] = []
        self.thread: Optional[threading.Thread] = None
        self._state_lock = threading.Lock()
        self._active_processes: Dict[str, subprocess.Popen] = {}
        self._executor: Optional[ThreadPoolExecutor] = None

    def get_status(self) -> Dict[str, Any]:
        with self._state_lock:
            total = len(self.items)
            completed = sum(1 for it in self.items if it.get("state") == "completed")
            failed = sum(1 for it in self.items if it.get("state") == "failed")
            processing = sum(1 for it in self.items if it.get("state") == "processing")
            canceled = sum(1 for it in self.items if it.get("state") == "canceled")
            
            elapsed = 0.0
            if self.is_running and self.start_time > 0:
                elapsed = time.time() - self.start_time
            elif self.end_time > self.start_time:
                elapsed = self.end_time - self.start_time

            pct = round((completed + failed) / total * 100, 1) if total > 0 else 0.0

            return {
                "task_id": self.task_id,
                "is_running": self.is_running,
                "cancel_requested": self.cancel_requested,
                "total": total,
                "completed": completed,
                "failed": failed,
                "processing": processing,
                "canceled": canceled,
                "progress_pct": pct,
                "elapsed_sec": round(elapsed, 1),
                "items": self.items,
                "settings": self.settings,
                "log_count": len(self.logs)
            }

    def add_log(self, level: str, message: str):
        now_str = datetime.now().strftime("%H:%M:%S")
        entry = {"time": now_str, "level": level, "msg": message}
        with self._state_lock:
            self.logs.append(entry)
            if len(self.logs) > self.max_logs:
                self.logs.pop(0)
        self._notify_subscribers({"type": "log", "data": entry})

    def _notify_subscribers(self, payload: Dict[str, Any]):
        for q in list(self.subscribers):
            try:
                q.put_nowait(payload)
            except Exception:
                pass

    def add_subscriber(self, q: asyncio.Queue):
        self.subscribers.append(q)

    def remove_subscriber(self, q: asyncio.Queue):
        if q in self.subscribers:
            self.subscribers.remove(q)

    def stop_task(self):
        with self._state_lock:
            if not self.is_running:
                return
            self.cancel_requested = True
            self.add_log("WARN", "⏹ 收到终止指令，立即暂停/终止所有正在进行与排队中的压制任务...")

            # 1. 立即强制杀死所有当前正在运行的 FFmpeg 进程
            for v_name, proc in list(self._active_processes.items()):
                try:
                    if proc.poll() is None:
                        proc.kill()
                except Exception as e:
                    logger.warning("Error killing process %s: %s", v_name, e)
            self._active_processes.clear()

            # 2. 取消线程池中尚未开始的排队任务
            if self._executor is not None:
                try:
                    self._executor.shutdown(wait=False, cancel_futures=True)
                except Exception as e:
                    logger.warning("Error cancelling executor futures: %s", e)

            # 3. 将所有未完成（进行中、排队中）的分集状态标记为 canceled
            for it in self.items:
                if it.get("state") in ("processing", "pending"):
                    it["state"] = "canceled"
                    it["error_msg"] = "已手动终止/暂停"

        self._notify_subscribers({"type": "progress", "data": self.get_status()})

    def start_batch(self, items: List[Dict[str, Any]], settings: Dict[str, Any]) -> bool:
        with self._state_lock:
            if self.is_running:
                return False

            self.is_running = True
            self.cancel_requested = False
            self.task_id = f"task_{int(time.time())}"
            self.start_time = time.time()
            self.end_time = 0.0
            self.settings = settings
            self.logs.clear()
            self._active_processes.clear()
            self._executor = None
            
            # 初始化分集状态（已完成的集数保留 completed 状态，实现断点续压）
            self.items = []
            for it in items:
                item_copy = dict(it)
                if item_copy.get("state") == "completed":
                    # 保持完成状态
                    pass
                else:
                    item_copy["state"] = "pending"
                    item_copy["duration_sec"] = 0.0
                    item_copy["error_msg"] = ""
                    item_copy["output_size_mb"] = 0.0
                self.items.append(item_copy)

        target_count = sum(1 for it in self.items if it.get("selected", True) and it.get("status") == "matched" and it.get("state") != "completed")
        self.add_log("INFO", f"启动批量压制任务 (总计 {len(items)} 集, 待压制 {target_count} 集, 并发: {settings.get('concurrency', 2)})")
        
        self.thread = threading.Thread(target=self._run_worker, daemon=True)
        self.thread.start()
        return True

    def _run_worker(self):
        settings = self.settings
        concurrency = int(settings.get("concurrency", 2))
        font_size = int(settings.get("font_size", 18))
        bottom_pct = float(settings.get("bottom_pct", 20.0))
        alignment = int(settings.get("alignment", 2))
        bitrate = settings.get("bitrate", "1200k")
        encoder = settings.get("encoder", "h264_videotoolbox")
        sync_overwrite = bool(settings.get("sync_overwrite", False))

        # 计算 ASS MarginV: 基于标准 ASS 288 高度
        margin_v = max(5, int(288 * (bottom_pct / 100.0)))
        force_style = f"FontSize={font_size},Alignment={alignment},MarginV={margin_v}"

        # 跨系统编码器自适应
        import platform
        if platform.system() != "Darwin" and encoder == "h264_videotoolbox":
            encoder = "h264_nvenc"  # Windows/Linux 优先尝试 NVENC，若无卡会自动回退 libx264

        ffmpeg_bin = find_executable("ffmpeg")
        ffprobe_bin = find_executable("ffprobe")

        self.add_log("INFO", f"底层引擎检测: FFmpeg -> {ffmpeg_bin}")
        self.add_log("INFO", f"字幕参数配置: 字号={font_size}px, 距底={bottom_pct}%, Alignment={alignment}, MarginV={margin_v}")
        self.add_log("INFO", f"编码器参数: {encoder}, 码率: {bitrate}, 同步覆盖原文件: {'是' if sync_overwrite else '否'}")

        # 过滤需要处理的项目（未完成且勾选的项目）
        target_items = [
            it for it in self.items 
            if it.get("selected", True) and it.get("status") == "matched" and it.get("state") != "completed"
        ]

        if not target_items:
            self.add_log("INFO", "选中的项目均已压制完成，无需重复处理。")
            with self._state_lock:
                self.is_running = False
                self.end_time = time.time()
            self._notify_subscribers({"type": "finish", "data": self.get_status()})
            return

        def process_one(item_dict: Dict[str, Any]):
            if self.cancel_requested:
                with self._state_lock:
                    item_dict["state"] = "canceled"
                    item_dict["error_msg"] = "已手动终止/暂停"
                return

            v_path = Path(item_dict["video_path"])
            s_path = Path(item_dict["sub_path"])
            out_path = Path(item_dict["output_path"])
            out_path.parent.mkdir(parents=True, exist_ok=True)
            
            tmp_out = out_path.parent / f"{out_path.name}.tmp.mp4"

            # 准备安全字幕临时文件（避免父路径中单引号、空格或特殊字符破坏 ffmpeg -vf 解析语法）
            clean_sub_dir = Path(tempfile.gettempdir()) / "press_sub_cache"
            clean_sub_dir.mkdir(parents=True, exist_ok=True)
            # 过滤后缀只保留字母数字，彻底避免例如 39'.srt 导致后缀带引号
            clean_ext = "".join(c for c in s_path.suffix.lower() if c.isalnum())
            if not clean_ext:
                clean_ext = "srt"
            safe_sub = clean_sub_dir / f"sub_{uuid.uuid4().hex[:12]}.{clean_ext}"
            try:
                shutil.copyfile(s_path, safe_sub)
            except Exception as e:
                with self._state_lock:
                    item_dict["state"] = "failed"
                    item_dict["error_msg"] = f"字幕预处理失败: {e}"
                self.add_log("ERROR", f"[{v_path.name}] 字幕预处理失败: {e}")
                self._notify_subscribers({"type": "progress", "data": self.get_status()})
                return

            with self._state_lock:
                if self.cancel_requested:
                    item_dict["state"] = "canceled"
                    item_dict["error_msg"] = "已手动终止/暂停"
                    if safe_sub.exists():
                        try:
                            safe_sub.unlink()
                        except OSError:
                            pass
                    return
                item_dict["state"] = "processing"
            self._notify_subscribers({"type": "progress", "data": self.get_status()})
            self.add_log("INFO", f"开始压制: {v_path.name} -> {out_path.name}")

            # 转义 safe_sub 路径，防止 Windows 冒号 C\: 或特殊字符导致 FFmpeg 滤镜解析失败
            safe_sub_arg = str(safe_sub.as_posix()).replace(":", r"\:").replace("'", r"\'")

            try:
                sync_fix = _detect_timestamp_sync_fix(ffprobe_bin, v_path)
                if sync_fix["mode"] == "normalize_both":
                    self.add_log(
                        "INFO",
                        f"[{v_path.name}] 检测到音画容器存在虚假跳空 (V+{sync_fix['v_gap']:.2f}s / A+{sync_fix['a_gap']:.2f}s)，已自动启用时间轴连续校准",
                    )
                elif sync_fix["mode"] == "pad_audio_silence":
                    self.add_log(
                        "INFO",
                        f"[{v_path.name}] 检测到音频采样缺失 (+{sync_fix['a_gap']:.2f}s)，已自动启用音轨静音填充校准",
                    )

                cmd = _build_ffmpeg_command(
                    ffmpeg_bin, v_path, tmp_out, safe_sub_arg, force_style, encoder, bitrate, sync_fix
                )

                t0 = time.time()
                proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                with self._state_lock:
                    self._active_processes[v_path.name] = proc

                stdout_b, stderr_b = proc.communicate()
                returncode = proc.returncode

                with self._state_lock:
                    self._active_processes.pop(v_path.name, None)

                dur_sec = round(time.time() - t0, 1)

                if self.cancel_requested:
                    if tmp_out.exists():
                        try:
                            tmp_out.unlink()
                        except OSError:
                            pass
                    with self._state_lock:
                        item_dict["state"] = "canceled"
                        item_dict["error_msg"] = "已手动终止/暂停"
                    self.add_log("WARN", f"[{v_path.name}] 任务已手动终止")
                    self._notify_subscribers({"type": "progress", "data": self.get_status()})
                    return

                # 若硬件加速失败，自动尝试 libx264 兜底
                if returncode != 0 and encoder != "libx264" and not self.cancel_requested:
                    self.add_log("WARN", f"[{v_path.name}] 硬件加速({encoder})失败，尝试切换 libx264 兜底...")
                    cmd = _build_ffmpeg_command(
                        ffmpeg_bin, v_path, tmp_out, safe_sub_arg, force_style, "libx264", bitrate, sync_fix
                    )
                    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                    with self._state_lock:
                        self._active_processes[v_path.name] = proc
                    stdout_b, stderr_b = proc.communicate()
                    returncode = proc.returncode
                    with self._state_lock:
                        self._active_processes.pop(v_path.name, None)

                if self.cancel_requested:
                    if tmp_out.exists():
                        try:
                            tmp_out.unlink()
                        except OSError:
                            pass
                    with self._state_lock:
                        item_dict["state"] = "canceled"
                        item_dict["error_msg"] = "已手动终止/暂停"
                    self.add_log("WARN", f"[{v_path.name}] 任务已手动终止")
                    self._notify_subscribers({"type": "progress", "data": self.get_status()})
                    return

                if returncode != 0:
                    if tmp_out.exists():
                        tmp_out.unlink()
                    err_text = stderr_b.decode("utf-8", errors="ignore")[-200:].strip()
                    with self._state_lock:
                        item_dict["state"] = "failed"
                        item_dict["error_msg"] = err_text
                    self.add_log("ERROR", f"[{v_path.name}] 压制失败: {err_text}")
                    self._notify_subscribers({"type": "progress", "data": self.get_status()})
                    return

                # 校验输出
                probe_cmd = [
                    ffprobe_bin, "-v", "error", "-show_entries", "format=duration",
                    "-of", "default=noprint_wrappers=1:nokey=1", str(tmp_out)
                ]
                probe = subprocess.run(probe_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
                try:
                    out_dur = float(probe.stdout.decode().strip())
                    if out_dur <= 0:
                        raise ValueError("输出时长为0")
                except Exception as e:
                    if tmp_out.exists():
                        tmp_out.unlink()
                    with self._state_lock:
                        item_dict["state"] = "failed"
                        item_dict["error_msg"] = f"文件完整性校验失败: {e}"
                    self.add_log("ERROR", f"[{v_path.name}] 校验失败: {e}")
                    self._notify_subscribers({"type": "progress", "data": self.get_status()})
                    return

                # 成功替换
                tmp_out.replace(out_path)
                size_mb = round(out_path.stat().st_size / (1024 * 1024), 1)

                # 同步覆盖源文件
                if sync_overwrite and out_path != v_path:
                    try:
                        shutil.copy2(out_path, v_path)
                    except Exception as e:
                        self.add_log("WARN", f"[{v_path.name}] 同步覆盖源文件失败: {e}")

                with self._state_lock:
                    item_dict["state"] = "completed"
                    item_dict["duration_sec"] = dur_sec
                    item_dict["output_size_mb"] = size_mb

                self.add_log("INFO", f"✓ [{v_path.name}] 压制完成 (耗时 {dur_sec}s, 大小 {size_mb}MB)")
                self._notify_subscribers({"type": "progress", "data": self.get_status()})

            finally:
                if safe_sub.exists():
                    try:
                        safe_sub.unlink()
                    except OSError:
                        pass

        # 使用线程池并发调度
        with ThreadPoolExecutor(max_workers=concurrency) as executor:
            self._executor = executor
            futures = [executor.submit(process_one, it) for it in target_items]
            for f in futures:
                try:
                    f.result()
                except Exception:
                    pass

        with self._state_lock:
            self.is_running = False
            self.end_time = time.time()
            total_elapsed = round(self.end_time - self.start_time, 1)

        status = self.get_status()
        if self.cancel_requested:
            self.add_log("WARN", f"⏹ 压制任务已成功终止暂停！总用时: {total_elapsed}秒 (已完成: {status['completed']}, 暂停/未完成: {status['canceled'] + status['failed']})")
        else:
            self.add_log("INFO", f"全部任务结束！总用时: {total_elapsed}秒 (成功: {status['completed']}, 失败: {status['failed']})")
        self._notify_subscribers({"type": "finish", "data": status})

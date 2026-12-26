# -*- coding: utf-8 -*-
"""封面 + 音频 → mp4 视频（分享卡片视频模式用）。

移植自 astrbot_plugin_music_parser（MIT，uuutt2023）的 core/video_synthesizer.py
（fix/v0.3.15-send-pipeline 分支，v0.3.16），按本插件现状裁剪：

- 封面由调用方以 bytes 传入（本插件已用 api.fetch_bytes 取过封面），不重复下载；
  传入为空时依次尝试从音频内嵌封面提取、Pillow 纯色占位图；
- ffmpeg 只探测已安装的 imageio-ffmpeg 或系统 PATH，不新增 pip 依赖；
- ffmpeg / ffprobe 子进程全部丢进线程池，不阻塞 event loop；
- 输出参数 fps / max_width / max_height 全部由配置传入，不硬编码。

已知限制：video 模式需要系统里有 ffmpeg；没有时 synthesize_cover_audio_video
返回 (False, "no ffmpeg")，上层据此降级到音频模式。
"""

from __future__ import annotations

import asyncio
import io
import shutil
import subprocess
from pathlib import Path
from typing import Optional, Tuple

from astrbot.api import logger

_FFMPEG_EXE: Optional[str] = None
_FFMPEG_PROBED = False

# 生成封面占位图时使用的颜色（与 music_parser 一致，避免纯黑视频气泡）
_PLACEHOLDER_COLOR = (30, 30, 30)


def reset_ffmpeg_cache() -> None:
    """测试用：清掉 ffmpeg 探测缓存。"""
    global _FFMPEG_EXE, _FFMPEG_PROBED
    _FFMPEG_EXE = None
    _FFMPEG_PROBED = False


def find_ffmpeg() -> Optional[str]:
    """探测可用的 ffmpeg（imageio-ffmpeg 优先，其次系统 PATH）。"""
    global _FFMPEG_EXE, _FFMPEG_PROBED
    if _FFMPEG_PROBED:
        return _FFMPEG_EXE
    _FFMPEG_PROBED = True

    try:
        import imageio_ffmpeg  # type: ignore

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).exists():
            _FFMPEG_EXE = exe
            logger.info(f"[ncm_player] 视频合成使用 imageio-ffmpeg: {exe}")
            return _FFMPEG_EXE
    except Exception:
        pass

    sys_ffmpeg = shutil.which("ffmpeg")
    if sys_ffmpeg:
        _FFMPEG_EXE = sys_ffmpeg
        logger.info(f"[ncm_player] 视频合成使用系统 ffmpeg: {sys_ffmpeg}")
        return _FFMPEG_EXE

    logger.warning(
        "[ncm_player] 未找到 ffmpeg，视频模式将降级为音频发送；"
        "安装 ffmpeg（系统包管理器或 pip install imageio-ffmpeg）后可启用"
    )
    return None


def _probe_tool(ffmpeg: str, name: str) -> Optional[str]:
    """按 ffmpeg 实际路径推导同目录工具，找不到再回退 PATH。"""
    sibling = Path(ffmpeg).with_name(name)
    if sibling.exists():
        return str(sibling)
    return shutil.which(name)


def _calc_video_size(
    cover_w: int, cover_h: int, max_w: int, max_h: int
) -> Tuple[int, int]:
    """按封面原比例缩放到 max_w x max_h 内（不裁切、不放大，宽高取偶数）。"""
    if cover_w <= 0 or cover_h <= 0:
        return max_w, max_h
    scale = min(max_w / cover_w, max_h / cover_h, 1.0)
    new_w = int(cover_w * scale)
    new_h = int(cover_h * scale)
    if new_w % 2 != 0:
        new_w += 1
    if new_h % 2 != 0:
        new_h += 1
    if new_w < 16:
        new_w = 16
    if new_h < 16:
        new_h = 16
    return new_w, new_h


def _probe_cover_size(cover_path: Path) -> Tuple[int, int]:
    """探测封面图尺寸 (w, h)；失败返回 (1920, 1080) 默认值。"""
    try:
        from PIL import Image

        with Image.open(cover_path) as img:
            w, h = img.size
        if w > 0 and h > 0:
            return w, h
    except Exception:
        pass
    try:
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            raise FileNotFoundError("ffmpeg 不可用")
        ffprobe = _probe_tool(ffmpeg, "ffprobe")
        if not ffprobe:
            raise FileNotFoundError("ffprobe 不可用")
        out = subprocess.check_output(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=width,height",
                "-of",
                "csv=s=x:p=0",
                str(cover_path),
            ],
            stderr=subprocess.STDOUT,
            timeout=10,
        ).decode().strip()
        w, h = out.split("x")
        return int(w), int(h)
    except Exception as exc:
        logger.debug(f"[ncm_player] 探测封面尺寸失败，用默认值 1920x1080: {exc!r}")
        return 1920, 1080


def _probe_duration(audio_path: Path, ffmpeg: str) -> float:
    """探测音频时长（秒）；失败返回 0。"""
    try:
        ffprobe = _probe_tool(ffmpeg, "ffprobe")
        if not ffprobe:
            return 0.0
        out = subprocess.check_output(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(audio_path),
            ],
            stderr=subprocess.STDOUT,
            timeout=10,
        ).decode().strip()
        return float(out)
    except Exception:
        return 0.0


def _extract_embedded_cover(audio_path: Path, target: Path) -> bool:
    """从音频文件内嵌封面提取（FLAC/MP3 常见）；失败返回 False。"""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return False
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            [
                ffmpeg,
                "-y",
                "-i",
                str(audio_path),
                "-an",
                "-vcodec",
                "copy",
                str(target),
            ],
            capture_output=True,
            timeout=20,
        )
        return (
            result.returncode == 0
            and target.exists()
            and target.stat().st_size > 0
        )
    except Exception as exc:
        logger.warning(f"[ncm_player] 提取内嵌封面失败: {exc!r}")
        return False


def _write_cover_bytes(data: bytes, target: Path) -> bool:
    """写入调用方给的封面字节；明显不是图片时返回 False。"""
    if not data:
        return False
    try:
        from PIL import Image

        with Image.open(io.BytesIO(data)) as img:
            img.verify()
    except Exception:
        return False
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target.exists() and target.stat().st_size > 0
    except OSError as exc:
        logger.warning(f"[ncm_player] 写入封面失败: {exc!r}")
        return False


def _write_placeholder_cover(target: Path) -> bool:
    try:
        from PIL import Image

        Image.new("RGB", (1920, 1080), color=_PLACEHOLDER_COLOR).save(
            target, "JPEG", quality=85
        )
        return True
    except Exception as exc:
        logger.warning(f"[ncm_player] 生成占位封面失败: {exc!r}")
        return False


def _run_ffmpeg_synth(
    audio_path: Path,
    cover_path: Path,
    output_path: Path,
    *,
    fps: int,
    max_width: int,
    max_height: int,
) -> bool:
    """同步调用 ffmpeg 合成：封面循环作图 + 音频转 AAC。"""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return False
    try:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        duration_sec = _probe_duration(audio_path, ffmpeg)
        cover_w, cover_h = _probe_cover_size(cover_path)
        target_w, target_h = _calc_video_size(
            cover_w, cover_h, max_width, max_height
        )
        fps = max(1, min(int(fps), 30))
        logger.info(
            f"[ncm_player] 卡片视频合成: 封面 {cover_w}x{cover_h} -> "
            f"{target_w}x{target_h} (max {max_width}x{max_height}, fps={fps})"
        )
        # 与 music_parser 原实现的一处差异：这里额外加 -shortest，音频结束即收尾；
        # 原实现只靠 -t <duration>，ffprobe 探测失败时循环图片会一直编码到超时。
        cmd = [
            ffmpeg,
            "-y",
            "-r",
            str(fps),
            "-loop",
            "1",
            "-i",
            str(cover_path),
            "-i",
            str(audio_path),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-tune",
            "stillimage",
            "-crf",
            "23",
            "-c:a",
            "aac",
            "-b:a",
            "256k",
            "-pix_fmt",
            "yuv420p",
            "-vf",
            f"scale={target_w}:{target_h}:force_original_aspect_ratio=decrease,"
            f"pad={target_w}:{target_h}:(ow-iw)/2:(oh-ih)/2:black",
            "-shortest",
        ]
        if duration_sec > 0:
            cmd.extend(["-t", str(duration_sec)])
        cmd.append(str(output_path))
        result = subprocess.run(cmd, capture_output=True, timeout=120)
        if result.returncode != 0:
            stderr = result.stderr.decode("utf-8", errors="ignore")[-300:]
            logger.warning(
                f"[ncm_player] 卡片视频 ffmpeg 失败 rc={result.returncode}: {stderr}"
            )
            return False
        if not output_path.exists() or output_path.stat().st_size < 1024:
            logger.warning(f"[ncm_player] 卡片视频输出无效: {output_path}")
            return False
        return True
    except subprocess.TimeoutExpired:
        logger.warning("[ncm_player] 卡片视频 ffmpeg 合成超时（120s）")
        return False
    except Exception as exc:
        logger.warning(f"[ncm_player] 卡片视频 ffmpeg 合成异常: {exc!r}")
        return False


async def synthesize_cover_audio_video(
    *,
    audio_path: Path,
    cover_bytes: Optional[bytes],
    output_path: Path,
    fps: int = 2,
    max_width: int = 1920,
    max_height: int = 1080,
) -> Tuple[bool, str]:
    """合成 封面+音频 的 mp4。返回 (是否成功, 信息/失败原因)。"""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        return False, "no ffmpeg"

    audio_path = Path(audio_path)
    output_path = Path(output_path)
    if not audio_path.exists():
        return False, f"audio not found: {audio_path}"

    fps = max(1, min(int(fps or 2), 30))
    max_width = max(64, min(int(max_width or 1920), 4096))
    max_height = max(64, min(int(max_height or 1080), 4096))
    loop = asyncio.get_running_loop()

    cover_path = output_path.parent / f".{output_path.name}.cover.jpg"
    cover_ok = False
    cover_source = ""

    if _write_cover_bytes(cover_bytes or b"", cover_path):
        cover_ok = True
        cover_source = "bytes"

    if not cover_ok:
        extracted = await loop.run_in_executor(
            None, _extract_embedded_cover, audio_path, cover_path
        )
        if extracted:
            cover_ok = True
            cover_source = "embedded"

    if not cover_ok:
        if _write_placeholder_cover(cover_path):
            cover_ok = True
            cover_source = "placeholder"

    if not cover_ok:
        return False, "no cover image available"

    logger.info(
        f"[ncm_player] 准备合成卡片视频: audio={audio_path.name} "
        f"cover={cover_path.name} ({cover_source}) -> {output_path.name}"
    )

    try:
        synth_ok = await loop.run_in_executor(
            None,
            lambda: _run_ffmpeg_synth(
                audio_path,
                cover_path,
                output_path,
                fps=fps,
                max_width=max_width,
                max_height=max_height,
            ),
        )
    finally:
        try:
            cover_path.unlink(missing_ok=True)
        except OSError:
            pass

    if synth_ok:
        size = output_path.stat().st_size
        logger.info(
            f"[ncm_player] 卡片视频合成成功: {output_path.name} "
            f"({size // 1024 // 1024}MB, cover={cover_source})"
        )
        return True, cover_source

    try:
        output_path.unlink(missing_ok=True)
    except OSError:
        pass
    return False, "ffmpeg failed"

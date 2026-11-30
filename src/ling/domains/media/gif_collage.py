"""E2 动图 3×3 九宫格拼图：将多帧 GIF 浓缩为单张 PNG 供视觉模型理解。

纯 Python + Pillow 实现；当 Pillow 不可用、字节为空、非 GIF 格式或数据损坏时，
优雅降级返回 ``GifCollageResult(ok=False, png_bytes=None, ...)``，绝不向上抛出未捕获异常。
"""

from __future__ import annotations

import hashlib
import io
from dataclasses import dataclass

try:
    from PIL import Image, UnidentifiedImageError
except ImportError:  # pragma: no cover - Pillow 缺失时的安全降级兜底
    Image = None  # type: ignore[assignment]
    UnidentifiedImageError = Exception  # type: ignore[assignment,misc]

GIF_MAGIC_HEADERS = (b"GIF87a", b"GIF89a")
GRID_COLS = 3
GRID_ROWS = 3
MAX_COLLAGE_TILES = GRID_COLS * GRID_ROWS
MAX_DECODE_FRAMES = 600
GRID_BG_RGB = (242, 244, 247)
TILE_BG_RGBA = (255, 255, 255, 255)
GRID_GAP_PX = 4


@dataclass(frozen=True)
class GifCollageResult:
    """GIF 3×3 九宫格拼图结果。"""

    ok: bool
    png_bytes: bytes | None
    frame_count: int
    sampled_indices: list[int]
    reason: str


def _evenly_spaced_positions(length: int, max_count: int) -> list[int]:
    if length <= 0 or max_count <= 0:
        return []
    if length <= max_count:
        return list(range(length))
    if max_count == 1:
        return [0]
    positions: list[int] = []
    seen: set[int] = set()
    for i in range(max_count):
        pos = round(i * (length - 1) / (max_count - 1))
        if pos not in seen:
            seen.add(pos)
            positions.append(pos)
    return positions


def _fit_within(width: int, height: int, tile_max_px: int) -> tuple[int, int]:
    w = max(1, width)
    h = max(1, height)
    peak = max(w, h)
    if peak <= tile_max_px:
        return w, h
    scale = tile_max_px / float(peak)
    return max(1, round(w * scale)), max(1, round(h * scale))


def build_gif_3x3_collage(
    gif_bytes: bytes,
    *,
    tile_max_px: int = 240,
) -> GifCollageResult:
    """将动图 GIF 均匀采样（相邻重复帧去重）最多 9 帧，合成为单张 3×3 PNG 九宫格接触印相图。"""
    if not isinstance(gif_bytes, (bytes, bytearray, memoryview)) or len(gif_bytes) == 0:
        return GifCollageResult(
            ok=False,
            png_bytes=None,
            frame_count=0,
            sampled_indices=[],
            reason="empty_input",
        )

    if tile_max_px <= 0:
        return GifCollageResult(
            ok=False,
            png_bytes=None,
            frame_count=0,
            sampled_indices=[],
            reason="invalid_tile_max_px",
        )

    raw = bytes(gif_bytes)
    if len(raw) < 6 or raw[:6] not in GIF_MAGIC_HEADERS:
        return GifCollageResult(
            ok=False,
            png_bytes=None,
            frame_count=0,
            sampled_indices=[],
            reason="not_gif",
        )

    if Image is None:
        return GifCollageResult(
            ok=False,
            png_bytes=None,
            frame_count=0,
            sampled_indices=[],
            reason="pillow_unavailable",
        )

    try:
        with Image.open(io.BytesIO(raw)) as img:
            if (img.format or "").upper() != "GIF":
                return GifCollageResult(
                    ok=False,
                    png_bytes=None,
                    frame_count=0,
                    sampled_indices=[],
                    reason="not_gif",
                )

            if img.width * img.height > 4_000_000:
                return GifCollageResult(False, None, 0, [], "frame_too_large")
            tile_w, tile_h = _fit_within(img.width, img.height, min(int(tile_max_px), 512))
            resample_filter = Image.Resampling.LANCZOS

            decoded_count = 0
            prev_digest: bytes | None = None
            unique_frames: list[tuple[int, Image.Image]] = []

            for frame_idx in range(MAX_DECODE_FRAMES):
                try:
                    img.seek(frame_idx)
                    if img.width * img.height > 4_000_000:
                        return GifCollageResult(False, None, 0, [], "frame_too_large")
                    rgba = img.convert("RGBA")
                except (EOFError, OSError, ValueError, SyntaxError):
                    # 若尾帧截断但前面已成功解码有效帧，则保留已解码部分；首帧即坏则视为损坏
                    break

                decoded_count += 1
                digest = hashlib.blake2b(rgba.tobytes(), digest_size=16).digest()
                if digest == prev_digest:
                    continue
                prev_digest = digest

                # 合成到纯白底板上，消除透明通道造成的黑底文字不可见问题
                flat_bg = Image.new("RGBA", rgba.size, TILE_BG_RGBA)
                composited = Image.alpha_composite(flat_bg, rgba).convert("RGB")
                unique_frames.append((frame_idx, composited.resize((tile_w, tile_h), resample_filter)))

            if decoded_count == 0 or not unique_frames:
                return GifCollageResult(
                    ok=False,
                    png_bytes=None,
                    frame_count=0,
                    sampled_indices=[],
                    reason="corrupt_gif",
                )

            picked_positions = _evenly_spaced_positions(len(unique_frames), MAX_COLLAGE_TILES)
            sampled_indices = [unique_frames[pos][0] for pos in picked_positions]
            sampled_images = [unique_frames[pos][1] for pos in picked_positions]

            gap = GRID_GAP_PX if min(tile_w, tile_h) >= 16 else 1
            canvas_w = GRID_COLS * tile_w + (GRID_COLS + 1) * gap
            canvas_h = GRID_ROWS * tile_h + (GRID_ROWS + 1) * gap
            canvas = Image.new("RGB", (canvas_w, canvas_h), GRID_BG_RGB)

            for slot_idx, frame_rgb in enumerate(sampled_images):
                row, col = divmod(slot_idx, GRID_COLS)
                if frame_rgb.size != (tile_w, tile_h):
                    tile_img = frame_rgb.resize((tile_w, tile_h), resample_filter)
                else:
                    tile_img = frame_rgb
                x = gap + col * (tile_w + gap)
                y = gap + row * (tile_h + gap)
                canvas.paste(tile_img, (x, y))

            out_buf = io.BytesIO()
            canvas.save(out_buf, format="PNG")
            png_data = out_buf.getvalue()

        return GifCollageResult(
            ok=True,
            png_bytes=png_data,
            frame_count=decoded_count,
            sampled_indices=sampled_indices,
            reason="ok",
        )
    except Image.DecompressionBombError:
        return GifCollageResult(False, None, 0, [], "frame_too_large")
    except (UnidentifiedImageError, OSError, ValueError, SyntaxError, OverflowError, MemoryError) as exc:
        return GifCollageResult(
            ok=False,
            png_bytes=None,
            frame_count=0,
            sampled_indices=[],
            reason=f"corrupt_gif:{type(exc).__name__}",
        )

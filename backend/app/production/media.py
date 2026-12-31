"""Render bounded declarative artwork and short non-musical sound effects into portable files."""

import io
import math
import random
import struct
import wave
from typing import Annotated, Literal

from PIL import Image, ImageDraw, ImageOps, UnidentifiedImageError
from pydantic import Field, model_validator

from app.ai.gateway import Record
from app.errors import AppError

Color = Annotated[str, Field(pattern=r"^#[0-9A-Fa-f]{6}([0-9A-Fa-f]{2})?$")]
Coord = Annotated[int, Field(ge=0, le=1000)]


class Shape(Record):
    kind: Literal["ellipse", "box", "polygon", "line"]
    points: list[Coord] = Field(min_length=4, max_length=160)
    fill: Color
    outline: Color
    width: int = Field(ge=0, le=120)

    @model_validator(mode="after")
    def coordinates(self):
        if len(self.points) % 2 or (self.kind == "polygon" and len(self.points) < 6):
            raise ValueError("坐标应成对出现，多边形至少需要三个顶点")
        if self.kind in ("ellipse", "box") and len(self.points) != 4:
            raise ValueError("椭圆和矩形需要两组对角坐标")
        return self


class Illustration(Record):
    shapes: list[Shape] = Field(min_length=1, max_length=144)


class Sweep(Record):
    signal: Literal["sine", "triangle", "noise"]
    start_hz: int = Field(ge=40, le=6800)
    end_hz: int = Field(ge=40, le=6800)
    offset_ms: int = Field(ge=0, le=750)
    length_ms: int = Field(ge=25, le=1500)
    volume: float = Field(ge=0.01, le=1)


class Effect(Record):
    layers: list[Sweep] = Field(min_length=1, max_length=6)


def png(image: Image.Image) -> bytes:
    if image.getchannel("A").getextrema()[1] < 24 or not image.getbbox():
        raise AppError(422, "empty_image", "素材没有可见内容")
    out = io.BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def decode_image(data: bytes, size: tuple[int, int] | None = None) -> bytes:
    try:
        with Image.open(io.BytesIO(data), formats=["PNG", "JPEG", "WEBP"]) as img:
            if img.width > 4096 or img.height > 4096 or getattr(img, "is_animated", False):
                raise AppError(422, "image_limits", "输入需为不超过 4096 像素的单帧图片")
            rgba = ImageOps.exif_transpose(img).convert("RGBA")
            rgba.info.clear()
            if size:
                rgba = ImageOps.pad(rgba, size, method=Image.Resampling.LANCZOS, color=(0, 0, 0, 0))
            return png(rgba)
    except (OSError, ValueError, Image.DecompressionBombError, UnidentifiedImageError) as ex:
        raise AppError(422, "image_invalid", "无法读取有效的 PNG、JPEG 或 WebP 图片") from ex


def draw(art: Illustration, width: int, height: int) -> bytes:
    scale = 3 if max(width, height) <= 768 else 1
    size = (width * scale, height * scale)
    canvas = Image.new("RGBA", size)
    for shape in art.shapes:
        points = [
            (round(x * (size[0] - 1) / 1000), round(y * (size[1] - 1) / 1000))
            for x, y in zip(shape.points[::2], shape.points[1::2], strict=True)
        ]
        layer = Image.new("RGBA", size)
        brush = ImageDraw.Draw(layer)
        stroke = max(1, round(min(size) * shape.width / 1000))
        params = {
            "fill": shape.fill,
            "outline": shape.outline if shape.width else None,
            "width": stroke,
        }
        if shape.kind in ("ellipse", "box"):
            (x, y), (a, b) = points
            area = (min(x, a), min(y, b), max(x, a), max(y, b))
            if shape.kind == "ellipse":
                brush.ellipse(area, **params)
            else:
                brush.rounded_rectangle(
                    area, radius=round(min(abs(x - a), abs(y - b)) * 0.22), **params
                )
        elif shape.kind == "polygon":
            brush.polygon(points, **params)
        else:
            brush.line(points, fill=shape.fill, width=stroke, joint="curve")
        canvas.alpha_composite(layer)
    return png(canvas.resize((width, height), Image.Resampling.LANCZOS))


def synthesize(effect: Effect, seed: str) -> bytes:
    rate = 24000
    randomizer = random.Random(seed)
    samples = [0.0] * (
        max(layer.offset_ms + layer.length_ms for layer in effect.layers) * rate // 1000
    )
    for layer in effect.layers:
        phase = 0.0
        count = layer.length_ms * rate // 1000
        offset = layer.offset_ms * rate // 1000
        for i in range(count):
            ratio = i / count
            hz = layer.start_hz * (layer.end_hz / layer.start_hz) ** ratio
            phase = (phase + hz / rate) % 1
            if layer.signal == "noise":
                value = randomizer.uniform(-1, 1)
            elif layer.signal == "triangle":
                value = 1 - 4 * abs(phase - 0.5)
            else:
                value = math.sin(math.tau * phase)
            envelope = min(1, i / (rate * 0.005)) * (1 - ratio) ** 1.6
            samples[offset + i] += value * layer.volume * envelope
    peak = max(map(abs, samples))
    if peak < 1e-5:
        raise AppError(422, "silent_sound", "音效没有有效波形")
    gain = 21000 / max(peak, 0.25)
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        wav.writeframes(struct.pack(f"<{len(samples)}h", *(int(v * gain) for v in samples)))
    return output.getvalue()

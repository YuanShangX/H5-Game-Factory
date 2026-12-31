"""Opt-in integration test. Sends three small requests to the configured provider."""

import asyncio
import os
import secrets
import struct
import zlib
from typing import Literal

import pytest

from app.ai.gateway import Gateway, Record, prompt
from app.config import get_settings
from app.runtime import active_settings

pytestmark = pytest.mark.skipif(os.getenv("H5_LIVE_MODEL") != "1", reason="opt-in provider calls")


class Score(Record):
    points: int


class Colour(Record):
    colour: Literal["red", "green", "blue"]


def solid(index):
    def chunk(kind, data):
        return (
            struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
        )

    pixel = bytes(255 if i == index else 0 for i in range(3))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 96, 96, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress((b"\x00" + pixel * 96) * 96))
        + chunk(b"IEND", b"")
    )


def test_real_model():
    client = Gateway(active_settings(get_settings()))

    async def check():
        n = secrets.randbelow(100) + 15
        chunks = []

        async def delta(text):
            chunks.append(text)

        result = await client.complete(
            prompt("Use JSON.", "Return points equal to " + str(n) + " + 7."),
            schema=Score,
            on_delta=delta,
        )
        assert result.parse(Score).points == n + 7 and "".join(chunks).strip() == result.text
        assert result.output_tokens and result.input_tokens
        request = await client.complete(
            prompt("Call the tool.", "Record " + str(n) + " points."),
            tools=[Score],
            tool_choice="Score",
        )
        assert len(request.calls) == 1 and request.calls[0].args == {"points": n}
        colour = secrets.randbelow(3)
        image = await client.complete(
            prompt(
                "Describe colour in JSON.",
                "What is the dominant colour of this picture?",
                [solid(colour)],
            ),
            schema=Colour,
        )
        assert image.parse(Colour).colour == ["red", "green", "blue"][colour]

    asyncio.run(check())

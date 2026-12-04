# Copyright 2026 James Ross
# SPDX-License-Identifier: Apache-2.0

"""Prepared output ownership at the injected native device boundary."""

import asyncio
import contextlib
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from aitts.adapters.callback_output import PreparedCallbackOutput
from aitts.application.audio_device import FakeAudioDevice
from aitts.playback import SoundDeviceSink
from aitts.streaming import SpoolingPCMStream
from tests.test_streaming_pipeline import ManualCallbackDevice, pcm

pytestmark = [
    pytest.mark.medium,
    pytest.mark.oracle(
        "one prepared device, silent idle output, explicit session and device completion"
    ),
]


def test_successive_sessions_reuse_output_and_leave_idle_silence() -> None:
    device = ManualCallbackDevice()
    route = FakeAudioDevice()
    prepared = PreparedCallbackOutput(route, device.open)
    finished = threading.Event()

    def render(output: Any, frames: int, underflow: bool) -> bool:  # noqa: FBT001 - native callback
        del frames, underflow
        output.fill(0.25)
        return False

    try:
        prepared.prepare()
        idle, running = device.block()
        assert running
        assert np.all(idle == 0)
        for _ in range(2):
            finished.clear()
            with prepared.session(
                samplerate=24000, channels=1, render=render, finished=finished.set
            ):
                block, running = device.block()
                assert running
                assert np.all(block == 0.25)
                assert finished.is_set()
            idle, running = device.block()
            assert running
            assert np.all(idle == 0)
        assert route.refreshes == 1
        route.identity = "new-output"
        with device.driving():
            prepared.prepare()
        assert route.refreshes == 2
    finally:
        with device.driving():
            prepared.close()


def test_unexpected_device_end_fails_session_and_next_prepare_reopens() -> None:
    device = ManualCallbackDevice()
    route = FakeAudioDevice()
    prepared = PreparedCallbackOutput(route, device.open)
    finished = threading.Event()

    def render(output: Any, frames: int, underflow: bool) -> bool:  # noqa: FBT001 - native callback
        del frames, underflow
        output.fill(0)
        return True

    try:
        with pytest.raises(RuntimeError, match="stopped unexpectedly"):  # noqa: PT012, SIM117 - fail on context exit
            with prepared.session(
                samplerate=24000, channels=1, render=render, finished=finished.set
            ):
                device.finished()
                assert finished.wait(1)
        with device.driving():
            prepared.prepare()
        assert route.refreshes == 2
        idle, running = device.block()
        assert running
        assert np.all(idle == 0)
    finally:
        with device.driving():
            prepared.close()


def test_renderer_failure_releases_owner_and_outputs_silence() -> None:
    device = ManualCallbackDevice()
    prepared = PreparedCallbackOutput(FakeAudioDevice(), device.open)
    finished = threading.Event()

    def render(output: Any, frames: int, underflow: bool) -> bool:  # noqa: FBT001 - native callback
        del output, frames, underflow
        msg = "seeded renderer failure"
        raise ValueError(msg)

    try:
        with pytest.raises(RuntimeError, match="seeded renderer failure"):  # noqa: PT012, SIM117 - fail on session exit
            with prepared.session(
                samplerate=24000, channels=1, render=render, finished=finished.set
            ):
                output, running = device.block()
                assert running is False
                assert np.all(output == 0)
                assert finished.wait(1)
    finally:
        with device.driving():
            prepared.close()


async def test_prepared_sink_recovers_when_output_device_disconnects_mid_stream(
    tmp_path: Path,
) -> None:
    # Test-Oracle: disconnecting an active output device mid-stream reopens on the new default
    # and finishes the utterance without failing.
    device = ManualCallbackDevice()
    route = FakeAudioDevice(identity="headphones")
    sink = SoundDeviceSink(device=route, open_callback_stream=device.open)
    source = SpoolingPCMStream(tmp_path / "clip.wav")
    source.append(pcm(*([8192] * 960)))
    source.finish()

    try:
        sink.prepare_output()
        sink.start_stream(source, artifact_id="clip")
        saw_speech = False
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            block, running = device.block()
            if running and np.any(block != 0):
                saw_speech = True
                break
            await asyncio.sleep(0.005)
        assert saw_speech, "active playback never emitted speech before disconnect"
        route.identity = "built-in-speakers"
        device.opened.clear()
        device.finished()
        assert await asyncio.to_thread(device.opened.wait, 1)
        with device.driving():
            natural = await sink.wait()
        assert natural is True
        assert sink.error is None
        assert route.refreshes >= 2
    finally:
        try:
            with device.driving():
                sink.close_output()
        finally:
            source.release()


def test_shutdown_prevents_late_output_preparation() -> None:
    from aitts.playback import SoundDeviceSink  # noqa: PLC0415 - native sink boundary

    device = ManualCallbackDevice()
    sink = SoundDeviceSink(device=FakeAudioDevice(), open_callback_stream=device.open)
    sink.close_output()
    try:
        sink.prepare_output()
        assert not device.opened.is_set()
    finally:
        sink.close_output()


@pytest.mark.parametrize("callback_ends", [False, True])
@pytest.mark.oracle(
    "native callback lifetime: closed or completed streams cannot deliver callbacks"
)
def test_manual_device_stops_callbacks_at_native_completion(*, callback_ends: bool) -> None:
    device = ManualCallbackDevice()
    calls: list[str] = []

    def render(output: Any, frames: int, underflow: bool) -> bool:  # noqa: FBT001 - native callback
        del frames, underflow
        calls.append("render")
        output.fill(0.25)
        return not callback_ends

    with contextlib.ExitStack() as stream:
        stream.enter_context(
            device.open(
                samplerate=24000,
                channels=1,
                render=render,
                finished=lambda: calls.append("finished"),
            )
        )
        device.block()
        if not callback_ends:
            stream.close()
        completed = calls.copy()
        output, running = device.block()
        assert calls == completed, "a retired device delivered another native callback"
        assert not running
        assert not output.any()

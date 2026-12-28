"""Small preview copies of heavy videos, so the browser never has to play the original."""
import asyncio
import hashlib
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from fractions import Fraction

import av
import numpy as np
from aiohttp import web

import folder_paths
from server import PromptServer

FOLDER = "burnetbase_preview"  # inside ComfyUI's temp folder, which is emptied on startup
MAX_SIDE = 640
MAX_FPS = 30
MAX_BIT_RATE = 8_000_000
MAX_PIXELS = 1920 * 1088
BROWSER_CODECS = {"h264", "vp8", "vp9", "av1"}
CLOCK = Fraction(1, 90000)

jobs = {}  # output name -> progress from 0 to 1, or None if it failed
worker = ThreadPoolExecutor(max_workers=1)  # one at a time, to leave the CPU for ComfyUI


def probe(path):
    with av.open(path) as container:
        stream = container.streams.video[0]
        fps = float(stream.average_rate or stream.guessed_rate or 24)
        duration = float(stream.duration * stream.time_base) if stream.duration else (container.duration or 0) / av.time_base
        bit_rate = os.path.getsize(path) * 8 / duration if duration else 0
        heavy = (
            bit_rate > MAX_BIT_RATE
            or stream.width * stream.height > MAX_PIXELS
            or not {"mp4", "webm"} & set(container.format.name.split(","))
            or stream.codec_context.name.removeprefix("lib") not in BROWSER_CODECS
            or stream.codec_context.pix_fmt not in ("yuv420p", "yuvj420p")
        )
        return {"fps": fps, "duration": duration, "heavy": heavy}


def make_preview(path, output, name, duration):
    partial = output + ".part"
    try:
        with av.open(path) as source, av.open(partial, "w", format="mp4", options={"movflags": "faststart"}) as target:
            video_in = source.streams.video[0]
            video_in.thread_type = "AUTO"
            video_in.codec_context.thread_count = max(1, (os.cpu_count() or 2) // 2)
            audio_in = source.streams.audio[0] if source.streams.audio else None
            video_out = audio_out = None
            if audio_in:
                audio_out = target.add_stream("aac", rate=44100, layout="stereo")
                audio_out.bit_rate = 96000
                resampler = av.AudioResampler(format="fltp", layout="stereo", rate=44100, frame_size=1024)
            origin = None
            next_time = 0.0
            samples = None
            waiting = []  # audio that arrives before the first video frame

            def write_audio(frame):
                nonlocal samples
                if samples is None:
                    samples = max(0, round(((frame.time or 0.0) - origin) * 44100))
                for part in resampler.resample(frame):
                    part.pts, part.time_base = samples, Fraction(1, 44100)
                    samples += part.samples
                    target.mux(audio_out.encode(part))

            for frame in source.decode(*[s for s in (video_in, audio_in) if s]):
                if isinstance(frame, av.AudioFrame):
                    write_audio(frame) if video_out else waiting.append(frame)
                    continue
                if frame.time is None:
                    continue
                if origin is None:
                    origin = frame.time
                time = frame.time - origin
                if time < next_time - 0.001:
                    continue
                next_time = max(next_time + 1 / MAX_FPS, time)
                scale = min(1.0, MAX_SIDE / max(frame.width, frame.height))
                width, height = (max(2, round(v * scale / 2) * 2) for v in (frame.width, frame.height))
                image = frame.to_ndarray(format="rgb24", width=width, height=height)
                if frame.rotation:
                    image = np.ascontiguousarray(np.rot90(image, int(round(frame.rotation / 90)) % 4))
                if video_out is None:
                    # Frequent keyframes make scrubbing quick.
                    video_out = target.add_stream("libx264", rate=MAX_FPS, options={"preset": "ultrafast", "crf": "27", "g": "10"})
                    video_out.height, video_out.width = image.shape[:2]
                    video_out.pix_fmt = "yuv420p"
                    video_out.codec_context.time_base = CLOCK
                small = av.VideoFrame.from_ndarray(image, format="rgb24")
                small.pts, small.time_base = round(time / CLOCK), CLOCK
                target.mux(video_out.encode(small))
                while waiting:
                    write_audio(waiting.pop(0))
                if duration:
                    jobs[name] = min(0.99, time / duration)
            if video_out is None:
                raise ValueError("no video frames")
            target.mux(video_out.encode())
            if audio_out:
                target.mux(audio_out.encode())
        os.replace(partial, output)
        jobs.pop(name, None)
    except Exception as e:
        logging.warning(f"[BurnetBase] could not make a preview of {os.path.basename(path)}: {e}")
        jobs[name] = None
        if os.path.exists(partial):
            os.remove(partial)


@PromptServer.instance.routes.get("/burnetbase/preview")
async def preview(request):
    """Frame rate and length of a video, and which file the player should use.

    Starts making a small copy if the video is heavy. The player asks again until it is ready.
    """
    video = request.query.get("video", "")
    base = folder_paths.annotated_filepath(video)[1] or folder_paths.get_input_directory()
    try:
        path = os.path.realpath(folder_paths.get_annotated_filepath(video))
    except ValueError:  # path outside the allowed folders
        return web.json_response({"error": "not found"}, status=404)
    if not path.startswith(os.path.realpath(base) + os.sep) or not os.path.isfile(path):
        return web.json_response({"error": "not found"}, status=404)
    try:
        info = await asyncio.to_thread(probe, path)
    except (av.error.FFmpegError, IndexError):
        return web.json_response({"error": "not a readable video"}, status=400)
    if not info.pop("heavy"):
        return web.json_response({**info, "status": "original"})

    stat = os.stat(path)
    name = hashlib.sha256(f"{path}|{stat.st_mtime_ns}|{stat.st_size}".encode()).hexdigest()[:24] + ".mp4"
    folder = os.path.join(folder_paths.get_temp_directory(), FOLDER)
    output = os.path.join(folder, name)
    if name in jobs:
        if jobs[name] is None:
            return web.json_response({**info, "status": "original"})
    elif os.path.isfile(output):
        return web.json_response({**info, "status": "ready", "filename": name, "subfolder": FOLDER})
    else:
        os.makedirs(folder, exist_ok=True)
        jobs[name] = 0.0
        worker.submit(make_preview, path, output, name, info["duration"])
    return web.json_response({**info, "status": "working", "progress": jobs.get(name) or 0.0})

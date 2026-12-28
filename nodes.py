import asyncio
import os
from fractions import Fraction

import av
import numpy as np
import torch
from aiohttp import web

import comfy.model_management
import comfy.utils
import folder_paths
from comfy_api.latest import InputImpl, Types
from server import PromptServer

BIGINT = 2**31 - 1


def fit_size(src_w, src_h, width, height):
    """Size that fits inside width x height (0 = no limit). Keeps the aspect ratio, never crops or enlarges."""
    scale = min(1.0, width / src_w if width else 1.0, height / src_h if height else 1.0)
    if scale == 1.0:
        return src_w, src_h
    # Even dimensions, because most video encoders require them.
    return tuple(max(2, int(v * scale / 2 + 0.5) * 2) for v in (src_w, src_h))


def nearest_exact(image, width, height):
    """Same sampling as torch's "nearest-exact", applied to the whole HWC frame."""
    src_h, src_w = image.shape[:2]
    if (src_w, src_h) == (width, height):
        return image
    ys = ((np.arange(height) + 0.5) * src_h / height).astype(np.int64).clip(0, src_h - 1)
    xs = ((np.arange(width) + 0.5) * src_w / width).astype(np.int64).clip(0, src_w - 1)
    return image[ys[:, None], xs]


def timed_frames(container, stream, native_rate):
    """Yields (frame, start, end) in seconds, relative to the first frame."""
    held, held_time, origin = None, 0.0, None
    for frame in container.decode(stream):
        comfy.model_management.throw_exception_if_processing_interrupted()
        time = frame.time
        if origin is None:
            origin = time or 0.0
        time = time - origin if time is not None else held_time + 1 / native_rate
        if held is not None:
            yield held, held_time, max(time, held_time)
        held, held_time = frame, time
    if held is not None:
        yield held, held_time, held_time + 1 / native_rate


def load_frames(path, force_rate, width, height, cap, skip_first, every_nth, seconds=None):
    """Returns (float images BHWC, output fps, start time of the clip in the file's own clock).

    seconds: optional (start, length), used instead of skip_first and cap. Length 0 = to the end.
    """
    kept = []
    with av.open(path) as container:
        if not container.streams.video:
            raise ValueError(f"BurnetBase: no video stream in {os.path.basename(path)}")
        stream = container.streams.video[0]
        stream.thread_type = "AUTO"
        native_rate = Fraction(stream.average_rate or stream.guessed_rate or 24)
        rate = Fraction(force_rate).limit_denominator(1001) if force_rate > 0 else native_rate
        if seconds is not None:
            start_s, length_s = seconds
            skip_first = round(start_s * rate)
            cap = max(1, round(length_s * rate / every_nth)) if length_s > 0 else 0

        expected = 0
        if stream.duration and stream.time_base:
            expected = max(0, int(stream.duration * stream.time_base * rate) - skip_first) // every_nth
        expected = min(expected, cap) if cap and expected else cap or expected
        progress = comfy.utils.ProgressBar(max(expected, 1))

        index = 0  # position in the (rate converted) frame sequence
        clip_start = None
        origin = None
        done = False
        for frame, start, end in timed_frames(container, stream, native_rate):
            if origin is None:
                origin = frame.time or 0.0
            if force_rate > 0:
                # This source frame is on screen for every output tick before `end`.
                repeats = 0
                while (index + repeats) / rate < end - 1e-6:
                    repeats += 1
            else:
                repeats = 1

            image = None
            for i in range(index, index + repeats):
                if i < skip_first or (i - skip_first) % every_nth:
                    continue
                if image is None:
                    image = frame.to_ndarray(format="rgb24")
                    if frame.rotation:  # phone videos are often stored sideways
                        image = np.rot90(image, int(round(frame.rotation / 90)) % 4)
                    if not kept:
                        size = fit_size(image.shape[1], image.shape[0], width, height)
                    image = np.ascontiguousarray(nearest_exact(image, *size))
                if clip_start is None:
                    clip_start = origin + (i / float(rate) if force_rate > 0 else start)
                kept.append(image)
                progress.update(1)
                if cap and len(kept) >= cap:
                    done = True
                    break
            index += repeats
            if done:
                break

    if not kept:
        raise ValueError(f"BurnetBase: no frames left to load. The video has {index} frames at this rate and the cut starts at frame {skip_first}.")

    # Frames stay 8-bit until here and are freed as they are converted, to keep peak RAM low.
    images = torch.empty((len(kept), *kept[0].shape), dtype=torch.float32)
    for i in range(len(kept)):
        images[i] = torch.from_numpy(kept[i])
        kept[i] = None
    return images.div_(255.0), rate / every_nth, clip_start


def load_audio(path, start, duration):
    """Audio for [start, start + duration) in the file's own clock, or None if there is none."""
    with av.open(path) as container:
        if not container.streams.audio:
            return None
        stream = container.streams.audio[0]
        sample_rate = stream.codec_context.sample_rate
        resampler = av.AudioResampler(format="fltp", rate=sample_rate)
        total = max(1, round(duration * sample_rate))
        output = None
        cursor = None
        if start > 1:
            container.seek(int((start - 1) * av.time_base))
        for decoded in container.decode(stream):
            comfy.model_management.throw_exception_if_processing_interrupted()
            if cursor is None:
                cursor = round(((decoded.time or 0.0) - start) * sample_rate)
            for frame in resampler.resample(decoded):
                data = frame.to_ndarray()
                if output is None:
                    output = np.zeros((data.shape[0], total), dtype=np.float32)
                begin, finish = max(cursor, 0), min(cursor + data.shape[1], total)
                if finish > begin:
                    output[:, begin:finish] = data[:, begin - cursor:finish - cursor]
                cursor += data.shape[1]
            if cursor >= total:
                break
    if output is None:
        return None
    return {"waveform": torch.from_numpy(output).unsqueeze(0), "sample_rate": sample_rate}


def video_fps(path):
    with av.open(path) as container:
        stream = container.streams.video[0]
        return float(stream.average_rate or stream.guessed_rate or 24)


@PromptServer.instance.routes.get("/burnetbase/info")
async def video_info(request):
    """Original frame rate of a video, which browsers don't expose. Used by the preview."""
    name = request.query.get("video", "")
    base = folder_paths.annotated_filepath(name)[1] or folder_paths.get_input_directory()
    try:
        path = os.path.realpath(folder_paths.get_annotated_filepath(name))
    except ValueError:  # path outside the allowed folders
        return web.json_response({"error": "not found"}, status=404)
    if not path.startswith(os.path.realpath(base) + os.sep) or not os.path.isfile(path):
        return web.json_response({"error": "not found"}, status=404)
    try:
        return web.json_response({"fps": await asyncio.to_thread(video_fps, path)})
    except (av.error.FFmpegError, IndexError):
        return web.json_response({"error": "not a readable video"}, status=400)


class BurnetBaseLoadVideo:
    @classmethod
    def INPUT_TYPES(cls):
        input_dir = folder_paths.get_input_directory()
        files = [f for f in os.listdir(input_dir) if os.path.isfile(os.path.join(input_dir, f))]
        files = sorted(folder_paths.filter_files_content_types(files, ["video"]))
        return {
            "required": {
                "video": (files, {"video_upload": True}),
                "force_rate": ("FLOAT", {"default": 24, "min": 0, "max": 240, "step": 1, "tooltip": "Convert to this frame rate. 0 keeps the original. Generate Text assumes 24 on its video input."}),
                "custom_width": ("INT", {"default": 512, "min": 0, "max": 8192, "step": 2, "tooltip": "Maximum width. 0 = no limit. The whole frame is always kept: never cropped, stretched or enlarged."}),
                "custom_height": ("INT", {"default": 0, "min": 0, "max": 8192, "step": 2, "tooltip": "Maximum height. 0 = no limit. If width is also set, the frame is fitted inside both."}),
                "frame_load_cap": ("INT", {"default": 0, "min": 0, "max": BIGINT, "tooltip": "Maximum number of frames to load. 0 = no limit."}),
                "skip_first_frames": ("INT", {"default": 0, "min": 0, "max": BIGINT, "tooltip": "Frames to skip at the start of the video."}),
                "select_every_nth": ("INT", {"default": 1, "min": 1, "max": BIGINT, "tooltip": "Keep every Nth frame in ALL outputs. 1 = every frame, 2 = every 2nd. To thin out only skip_n_images, use the setting below."}),
                "skip_n_frames": ("INT", {"default": 23, "min": 0, "max": BIGINT, "display_name": "skip_n_images: frames to skip", "tooltip": "Only changes the skip_n_images output. Keeps 1 frame, skips this many, then repeats. 0 = keep every frame, 1 = every 2nd, 2 = every 3rd. At 24 FPS: 23 = 1 frame per second, 11 = 2 per second, 47 = 1 every 2 seconds."}),
            },
            "optional": {
                "time_unit": (["frames", "seconds"], {"default": "frames", "tooltip": "Set the cut in frames or in seconds. Switching converts the values for you."}),
                "start_seconds": ("FLOAT", {"default": 0, "min": 0, "max": 1e6, "step": 0.1, "round": 0.001, "tooltip": "Where the cut starts, in seconds. Used when time_unit is seconds."}),
                "length_seconds": ("FLOAT", {"default": 0, "min": 0, "max": 1e6, "step": 0.1, "round": 0.001, "tooltip": "How long the cut is, in seconds. 0 = to the end. Used when time_unit is seconds."}),
            },
        }

    RETURN_TYPES = ("IMAGE", "VIDEO", "AUDIO", "IMAGE", "INT", "FLOAT", "FLOAT", "INT")
    RETURN_NAMES = ("images", "video", "audio", "skip_n_images", "loaded_frame_count", "fps", "skip_n_fps", "skip_n_frame_count")
    OUTPUT_TOOLTIPS = (
        "All loaded frames. Connect to the videos input of Generate Text.",
        "The reduced video, with audio.",
        "Audio matching the loaded frames. Empty if the video has no sound.",
        "Fewer frames: keeps 1, skips the number you set, then repeats. For inputs that treat every frame as a separate image.",
        "Number of frames loaded into images and video, after force_rate, frame_load_cap and the other settings.",
        "Frame rate of images and video.",
        "Frame rate of skip_n_images. Connect to Create Video so it plays at normal speed.",
        "Number of frames in skip_n_images.",
    )
    FUNCTION = "load"
    CATEGORY = "BurnetBase"
    DESCRIPTION = "Loads a video at a reduced size and frame count, without cropping."

    def load(self, video, force_rate, custom_width, custom_height, frame_load_cap, skip_first_frames, select_every_nth, skip_n_frames, time_unit="frames", start_seconds=0, length_seconds=0):
        path = folder_paths.get_annotated_filepath(video)
        seconds = (start_seconds, length_seconds) if time_unit == "seconds" else None
        images, fps, start = load_frames(path, force_rate, custom_width, custom_height, frame_load_cap, skip_first_frames, select_every_nth, seconds)
        audio = load_audio(path, start, float(len(images) / fps))
        video_out = InputImpl.VideoFromComponents(Types.VideoComponents(images=images, audio=audio, frame_rate=fps))
        thinned = images[::skip_n_frames + 1]
        thinned_fps = float(fps / (skip_n_frames + 1))
        print(f"[BurnetBase] {video}: {len(images)} frames at {images.shape[2]}x{images.shape[1]}, {float(fps):.3f} fps; skip_n_images: {len(thinned)} frames, {thinned_fps:.3f} fps")
        return (images, video_out, audio, thinned, len(images), float(fps), thinned_fps, len(thinned))

    @classmethod
    def IS_CHANGED(cls, video, **kwargs):
        return os.path.getmtime(folder_paths.get_annotated_filepath(video))

    @classmethod
    def VALIDATE_INPUTS(cls, video):
        if not folder_paths.exists_annotated_filepath(video):
            return f"Invalid video file: {video}"
        return True


NODE_CLASS_MAPPINGS = {"BurnetBaseLoadVideo": BurnetBaseLoadVideo}
NODE_DISPLAY_NAME_MAPPINGS = {"BurnetBaseLoadVideo": "BurnetBase Load Video (Upload)"}

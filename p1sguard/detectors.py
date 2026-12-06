"""The two failure detectors and the rules that turn their per-frame scores into an alert.

PrintGuard Standard (https://github.com/oliverbravery/PrintGuard, weights AGPL-3.0,
(C) Oliver Bravery): a classifier that outputs P(failure) for a square image.

Obico first-gen detector (https://github.com/TheSpaghettiDetective/obico-server,
AGPL-3.0): a YOLOv2 box detector for "failure"; its per-frame score is the sum of
box confidences, smoothed by the rule ported from backend/lib/prediction.py.
"""

import json
import logging
import math
from pathlib import Path

import numpy as np
import onnxruntime as ort
from PIL import Image, ImageFilter

log = logging.getLogger(__name__)


def _session(path: Path, threads: int) -> ort.InferenceSession:
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = threads
    opts.inter_op_num_threads = 1
    opts.log_severity_level = 3
    return ort.InferenceSession(str(path), opts, providers=["CPUExecutionProvider"])


def crop(img: Image.Image, box) -> Image.Image:
    """box = [x, y, w, h] as fractions of the frame; empty/None means the whole frame."""
    if not box:
        return img
    x, y, w, h = box
    W, H = img.size
    return img.crop((round(x * W), round(y * H), round((x + w) * W), round((y + h) * H)))


def square_tiles(img: Image.Image, min_overlap: float = 0.2) -> list[Image.Image]:
    """Covers a non-square frame with full-height squares overlapping by >= min_overlap.

    PrintGuard's classifier was trained on squares; scoring only the centre square of a
    16:9 frame would ignore both sides of the bed.
    """
    W, H = img.size
    side, long = min(W, H), max(W, H)
    if long <= side * (1 + min_overlap):
        starts = [(long - side) // 2]
    else:
        n = math.ceil((long - side) / (side * (1 - min_overlap))) + 1
        step = (long - side) / (n - 1)
        starts = [round(i * step) for i in range(n)]
    if W >= H:
        return [img.crop((s, 0, s + side, side)) for s in starts]
    return [img.crop((0, s, side, s + side)) for s in starts]


class PrintGuardModel:
    def __init__(self, model_dir: Path, threads: int = 4, blur_px: float = 0.0):
        # Gaussian blur radius in pixels at 720p, applied before scoring. On the P1S the
        # bed fills the frame early in a print and a textured/glitter plate's sparkle
        # reads as "failure" to the model; a few pixels of blur removes the sparkle while
        # filament strands survive. Scaled with frame height so crops/other sizes match.
        self.blur_px = blur_px
        meta = json.loads((model_dir / "metadata.json").read_text())
        if meta.get("output") != "probability":
            raise ValueError(f"{model_dir}: only probability-output PrintGuard models are supported")
        pre = meta["preprocessing"]
        self.resize = int(pre["resize_shortest_edge_px"])
        self.size = int(pre["center_crop_px"])
        self.grey = pre["color"] == "grey"
        self.mean = np.asarray(pre["normalise_mean"], dtype=np.float32)
        self.std = np.asarray(pre["normalise_std"], dtype=np.float32)
        self.session = _session(model_dir / "model.onnx", threads)
        self.input = self.session.get_inputs()[0].name

    def _tensor(self, img: Image.Image) -> np.ndarray:
        # torchvision eval transform: Resize(shortest edge, PIL bilinear) -> CenterCrop -> Normalize.
        w, h = img.size
        if w <= h:
            size = (self.resize, int(self.resize * h / w))
        else:
            size = (int(self.resize * w / h), self.resize)
        img = img.resize(size, Image.Resampling.BILINEAR)
        if self.grey:
            img = img.convert("L").convert("RGB")
        left = int(round((size[0] - self.size) / 2.0))
        top = int(round((size[1] - self.size) / 2.0))
        px = np.asarray(img.crop((left, top, left + self.size, top + self.size)), dtype=np.float32) / 255.0
        return ((px - self.mean) / self.std).transpose(2, 0, 1)[np.newaxis].astype(np.float32)

    def score(self, img: Image.Image) -> float:
        """Highest P(failure) over the frame's squares. Calibration is baked into the graph."""
        if self.blur_px > 0:
            img = img.filter(ImageFilter.GaussianBlur(self.blur_px * img.height / 720))
        return max(
            float(self.session.run(["prob"], {self.input: self._tensor(t)})[0].reshape(-1)[0])
            for t in square_tiles(img)
        )


def _linear_axis(src: int, dst: int):
    # Matches OpenCV INTER_LINEAR sample positions (half-pixel centres, edge clamping).
    f = (np.arange(dst) + 0.5) * (src / dst) - 0.5
    i0 = np.floor(f).astype(np.int64)
    w = f - i0
    low = i0 < 0
    i0[low], w[low] = 0, 0.0
    high = i0 >= src - 1
    i0[high], w[high] = src - 1, 0.0
    return i0, np.minimum(i0 + 1, src - 1), w.astype(np.float32)


def resize_linear(a: np.ndarray, width: int, height: int) -> np.ndarray:
    """cv2.resize(a, (width, height), interpolation=cv2.INTER_LINEAR) without OpenCV.

    Obico's model was trained on frames resized this way (no antialiasing), which
    differs noticeably from PIL's bilinear filter on large downscales.
    """
    y0, y1, wy = _linear_axis(a.shape[0], height)
    x0, x1, wx = _linear_axis(a.shape[1], width)
    a = a.astype(np.float32)
    wx = wx[None, :, None]
    top = a[y0][:, x0] * (1 - wx) + a[y0][:, x1] * wx
    bottom = a[y1][:, x0] * (1 - wx) + a[y1][:, x1] * wx
    out = top * (1 - wy)[:, None, None] + bottom * wy[:, None, None]
    return np.clip(np.rint(out), 0, 255).astype(np.uint8)


def _nms(boxes: np.ndarray, scores: np.ndarray, thresh: float) -> list[int]:
    x1, y1, x2, y2 = boxes.T
    areas = (x2 - x1) * (y2 - y1)
    order, keep = scores.argsort()[::-1], []
    while order.size:
        i, rest = order[0], order[1:]
        keep.append(int(i))
        w = np.maximum(0.0, np.minimum(x2[i], x2[rest]) - np.maximum(x1[i], x1[rest]))
        h = np.maximum(0.0, np.minimum(y2[i], y2[rest]) - np.maximum(y1[i], y1[rest]))
        inter = w * h
        order = rest[inter / (areas[i] + areas[rest] - inter) <= thresh]
    return keep


class ObicoModel:
    BOX_THRESH = 0.08  # ml_api/server.py THRESH
    NMS_THRESH = 0.45

    def __init__(self, path: Path, threads: int = 4):
        self.session = _session(path, threads)
        inp = self.session.get_inputs()[0]
        self.input, (_, _, self.h, self.w) = inp.name, inp.shape

    def detections(self, img: Image.Image) -> list[tuple[float, tuple]]:
        """[(confidence, (x1, y1, x2, y2) as fractions)] after thresholding and NMS."""
        x = resize_linear(np.asarray(img.convert("RGB")), self.w, self.h)
        x = x.transpose(2, 0, 1)[np.newaxis].astype(np.float32) / 255.0
        boxes, confs = self.session.run(["boxes", "confs"], {self.input: x})
        boxes, conf = boxes[0, :, 0], confs[0].max(axis=1)
        keep = conf > self.BOX_THRESH
        boxes, conf = boxes[keep], conf[keep]
        return [(float(conf[i]), tuple(float(v) for v in boxes[i])) for i in _nms(boxes, conf, self.NMS_THRESH)]

    def score(self, img: Image.Image) -> float:
        return sum(c for c, _ in self.detections(img))


class PrintGuardRule:
    """Fires once `consecutive` frames in a row score >= threshold (PrintGuard's watchdog)."""

    def __init__(self, threshold: float, consecutive: int):
        self.threshold, self.consecutive = threshold, consecutive
        self.streak = 0

    def reset(self):
        self.streak = 0

    def update(self, score: float) -> bool:
        self.streak = self.streak + 1 if score >= self.threshold else 0
        return self.streak >= self.consecutive


class ObicoRule:
    """Port of Obico's first-gen is_failing() with FD_1ST_GEN_PARAMS.

    The long rolling mean is a per-camera baseline (it absorbs a camera that always
    sees a little "failure", e.g. a glittery plate), so it persists across prints
    and restarts. Everything else resets at the start of each print.
    """

    EWM_SPAN = 12
    ROLLING_WIN_SHORT = 310
    ROLLING_WIN_LONG = 7200
    THRESHOLD_LOW = 0.38
    THRESHOLD_HIGH = 0.78
    INIT_SAFE_FRAME_NUM = 30
    ROLLING_MEAN_SHORT_MULTIPLE = 3.8
    # Deviation from Obico: the baseline starts as if it had already seen this many
    # clean (p=0) frames. Obico's printers have months of history; with an empty
    # baseline the first failure on a fresh install just becomes the new "normal"
    # and never alerts. 360 frames = 30 min at the default 5 s interval.
    BASELINE_PRIOR_FRAMES = 360

    def __init__(self, sensitivity: float, state_file: Path):
        self.sensitivity, self.state_file = sensitivity, state_file
        try:
            s = json.loads(state_file.read_text())
            self.rolling_mean_long, self.lifetime_frames = float(s["rolling_mean_long"]), int(s["lifetime_frames"])
        except (OSError, ValueError, KeyError):
            self.rolling_mean_long, self.lifetime_frames = 0.0, 0
        self.reset()

    def reset(self):
        self.frames, self.ewm_mean, self.rolling_mean_short = 0, 0.0, 0.0

    @staticmethod
    def _rolling(p: float, mean: float, count: int, window: int) -> float:
        return mean + (p - mean) / float(window if window <= count else count + 1)

    def update(self, p: float) -> bool:
        alpha = 2 / (self.EWM_SPAN + 1)
        self.frames += 1
        self.lifetime_frames += 1
        self.ewm_mean = p * alpha + self.ewm_mean * (1 - alpha)
        self.rolling_mean_short = self._rolling(p, self.rolling_mean_short, self.frames, self.ROLLING_WIN_SHORT)
        self.rolling_mean_long = self._rolling(
            p, self.rolling_mean_long, self.lifetime_frames + self.BASELINE_PRIOR_FRAMES, self.ROLLING_WIN_LONG
        )
        if self.lifetime_frames % 20 == 0:
            self.save()
        return self.failing()

    @property
    def adjusted(self) -> float:
        return (self.ewm_mean - self.rolling_mean_long) * self.sensitivity

    def failing(self) -> bool:
        if self.frames < self.INIT_SAFE_FRAME_NUM:
            return False
        adj = self.adjusted
        if adj < self.THRESHOLD_LOW:
            return False
        if adj > self.THRESHOLD_HIGH:
            return True
        return adj > (self.rolling_mean_short - self.rolling_mean_long) * self.ROLLING_MEAN_SHORT_MULTIPLE

    def save(self):
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps({"rolling_mean_long": self.rolling_mean_long, "lifetime_frames": self.lifetime_frames}))
            tmp.replace(self.state_file)
        except OSError as e:
            log.warning("could not save Obico baseline: %s", e)

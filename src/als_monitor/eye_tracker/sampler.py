"""
Background eye-sampling thread.

Keeps the camera + pupil detection off the display thread so that target
presentation timing is not delayed by image processing.
"""

import math
import os
import threading
import time
from collections import deque

import cv2
import numpy as np

from . import config
from .camera import create_camera
from .face_tracker import create_tracker


class EyeSampler:
    """Continuously produces timestamped PupilSample objects."""

    def __init__(self, buffer_seconds=10.0, expected_fps=120,
                 video_path=None):
        self.camera = create_camera()
        self.tracker = None
        maxlen = max(600, int(buffer_seconds * expected_fps))
        self._samples = deque(maxlen=maxlen)
        self._lock = threading.Lock()
        self._thread = None
        self._stop = threading.Event()
        self._capture_ready = threading.Condition()
        self._pending_frame = None
        self._capture_thread = None
        self._video_ready = threading.Condition()
        self._video_queue = deque(maxlen=8)
        self._video_thread = None
        self._video_done = False
        self._capture_times = deque(maxlen=maxlen)
        self._tracking_times = deque(maxlen=maxlen)
        self.frames_skipped = 0
        self.video_frames_skipped = 0
        self.error = None            # last fatal capture error, if any
        self.frames_captured = 0
        self.frames_dropped = 0      # frames where detection failed
        self.latest_frame = None     # for the optional debug preview
        self.latest_sample = None
        self.latest_position_status = None
        self.video_path = video_path
        self._video_writer = None
        self._video_failed = False
        self._video_start_timestamp = None
        self._video_frames_written = 0
        self._video_last_frame = None

    def _write_timed_frame(self, frame, timestamp):
        """Resample capture timestamps onto the AVI's constant-FPS timeline."""
        fps = float(config.ANNOTATED_VIDEO_FPS)
        if self._video_start_timestamp is None:
            self._video_start_timestamp = timestamp
            self._video_writer.write(frame)
            self._video_frames_written = 1
            self._video_last_frame = frame
            return

        target_index = max(0, int(round(
            (timestamp - self._video_start_timestamp) * fps)))
        if target_index < self._video_frames_written:
            return

        while self._video_frames_written < target_index:
            self._video_writer.write(self._video_last_frame)
            self._video_frames_written += 1
        self._video_writer.write(frame)
        self._video_frames_written += 1
        self._video_last_frame = frame

    def _write_annotated_video(self, gray, sample):
        if not self.video_path or self._video_failed:
            return
        if self._video_start_timestamp is not None:
            elapsed = sample.timestamp - self._video_start_timestamp
            if round(elapsed * config.ANNOTATED_VIDEO_FPS) < self._video_frames_written:
                return
        if self._video_writer is None:
            height, width = gray.shape[:2]
            os.makedirs(os.path.dirname(self.video_path) or ".", exist_ok=True)
            fourcc = cv2.VideoWriter_fourcc(*"MJPG")
            self._video_writer = cv2.VideoWriter(
                self.video_path, fourcc, float(config.ANNOTATED_VIDEO_FPS),
                (width, height), True)
            if not self._video_writer.isOpened():
                print("[video] Could not create annotated eye video: %s" %
                      self.video_path, flush=True)
                self._video_writer.release()
                self._video_writer = None
                self._video_failed = True
                return
            print("[video] Saving annotated eye video: %s" % self.video_path,
                  flush=True)

        view = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR) if gray.ndim == 2 else gray.copy()
        found = (sample.found and not math.isnan(sample.x) and
                 not math.isnan(sample.y))
        if found:
            centre = (int(round(sample.x)), int(round(sample.y)))
            radius = max(4, int(round(sample.radius)))
            cv2.circle(view, centre, radius, (0, 255, 0), 2)
            cv2.drawMarker(view, centre, (0, 0, 255), cv2.MARKER_CROSS,
                           16, 1)
            status = "Pupil detected | confidence %.2f" % sample.confidence
            colour = (0, 255, 0)
        else:
            status = "Pupil not detected"
            colour = (0, 128, 255)
        cv2.rectangle(view, (0, 0), (view.shape[1], 54), (0, 0, 0), -1)
        cv2.putText(view, status, (10, 22), cv2.FONT_HERSHEY_SIMPLEX,
                    0.52, colour, 1, cv2.LINE_AA)
        cv2.putText(view, "t=%.6f" % sample.timestamp, (10, 45),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.45, (220, 220, 220), 1,
                    cv2.LINE_AA)
        self._write_timed_frame(np.ascontiguousarray(view), sample.timestamp)

    # ------------------------------------------------------------------
    def start(self):
        self.tracker = create_tracker()
        self.camera.start()          # raises CameraError - handled by caller
        self._stop.clear()
        if self.video_path:
            self._video_thread = threading.Thread(target=self._run_video, daemon=True)
            self._video_thread.start()
        self._capture_thread = threading.Thread(target=self._run_capture, daemon=True)
        self._capture_thread.start()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run_capture(self):
        while not self._stop.is_set():
            try:
                timestamp, gray = self.camera.capture()
            except Exception as exc:
                self.error = exc
                with self._capture_ready:
                    self._capture_ready.notify_all()
                break
            with self._capture_ready:
                self._capture_times.append(timestamp)
                if self._pending_frame is not None:
                    self.frames_skipped += 1
                self._pending_frame = timestamp, gray
                self._capture_ready.notify()

    def _run(self):
        while not self._stop.is_set():
            with self._capture_ready:
                self._capture_ready.wait_for(lambda: self._pending_frame is not None
                                             or self.error is not None
                                             or self._stop.is_set())
                if self._stop.is_set() or self.error is not None:
                    break
                timestamp, gray = self._pending_frame
                self._pending_frame = None
            started = time.perf_counter()
            try:
                sample = self.tracker.detect(gray, timestamp)
            except Exception as exc:
                self.error = exc
                break
            self.frames_captured += 1
            if not sample.found:
                self.frames_dropped += 1

            if self._video_thread is not None and not self._video_failed:
                with self._video_ready:
                    if len(self._video_queue) == self._video_queue.maxlen:
                        self.video_frames_skipped += 1
                    self._video_queue.append((gray, sample))
                    self._video_ready.notify()

            with self._lock:
                self._tracking_times.append((timestamp, time.perf_counter() - started))
                self._samples.append(sample)
                self.latest_sample = sample
                self.latest_frame = gray
                position = getattr(self.tracker, "position_status", None)
                self.latest_position_status = (dict(position)
                                               if position is not None else None)

    def _run_video(self):
        try:
            while True:
                with self._video_ready:
                    self._video_ready.wait_for(lambda: self._video_queue or self._video_done)
                    if not self._video_queue:
                        break
                    gray, sample = self._video_queue.popleft()
                self._write_annotated_video(gray, sample)
        except Exception as exc:
            self._video_failed = True
            print("[video] Annotated recording failed: %s" % exc, flush=True)
        finally:
            if self._video_writer is not None:
                self._video_writer.release()
                self._video_writer = None

    def timing_snapshot(self, start, end):
        with self._capture_ready:
            captures = [t for t in self._capture_times if start <= t <= end]
        with self._lock:
            processing = [dt for t, dt in self._tracking_times if start <= t <= end]
        return captures, processing

    # ------------------------------------------------------------------
    def get_samples(self, t_start, t_end):
        """All samples with t_start <= timestamp <= t_end (time-ordered)."""
        with self._lock:
            return [s for s in self._samples if t_start <= s.timestamp <= t_end]

    def get_recent(self, seconds, now):
        return self.get_samples(now - seconds, now)

    def clear(self):
        with self._lock:
            self._samples.clear()

    def get_latest_preview(self):
        """Return a consistent frame/sample snapshot for video feedback."""
        with self._lock:
            frame = None if self.latest_frame is None else self.latest_frame.copy()
            return frame, self.latest_sample

    def get_position_status(self):
        with self._lock:
            return (dict(self.latest_position_status)
                    if self.latest_position_status is not None else None)

    def is_alive(self):
        return self._thread is not None and self._thread.is_alive()

    def stop(self):
        self._stop.set()
        with self._capture_ready:
            self._capture_ready.notify_all()
        if self._capture_thread is not None:
            self._capture_thread.join(timeout=2.0)
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            if not self._thread.is_alive():
                self._thread = None
        if self._capture_thread is None or not self._capture_thread.is_alive():
            self.camera.stop()
        else:
            print("[camera] Capture did not exit before shutdown", flush=True)
        if self._video_thread is not None:
            with self._video_ready:
                self._video_done = True
                self._video_ready.notify()
            self._video_thread.join(timeout=5.0)
            if self._video_thread.is_alive():
                print("[video] Annotated recording is still finalizing", flush=True)
        if self.tracker is not None and (self._thread is None or not self._thread.is_alive()):
            close = getattr(self.tracker, "close", None)
            if close:
                close()
            self.tracker = None

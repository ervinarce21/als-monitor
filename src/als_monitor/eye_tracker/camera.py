"""
CSI (Picamera2) and webcam (OpenCV) access.

Returns grayscale frames with a monotonic timestamp on the SAME clock as
time.perf_counter(), so frame times and target-onset times are comparable.
"""

import time
import argparse
import os
import sys
from pathlib import Path

import numpy as np

try:
    from picamera2 import Picamera2
    PICAMERA2_AVAILABLE = True
    _PICAMERA2_IMPORT_ERROR = None
except Exception as exc:          # pragma: no cover - depends on host
    PICAMERA2_AVAILABLE = False
    _PICAMERA2_IMPORT_ERROR = exc

from . import config


class CameraError(RuntimeError):
    """Raised for any camera initialisation or capture failure."""


def configure_camera(argv=None, module="als_monitor.eye_tracker"):
    parser = argparse.ArgumentParser(description="NEXA eye camera options")
    parser.add_argument("--camera", choices=("usb-eye", "csi", "webcam"),
                        default=config.CAMERA_BACKEND)
    parser.add_argument("--webcam-index", type=int, default=config.WEBCAM_INDEX)
    args = parser.parse_args(argv)
    if args.webcam_index < 0:
        parser.error("--webcam-index must be nonnegative")
    if args.camera == "webcam":
        root = Path(__file__).resolve().parents[3]
        executable = root / ".venv-shoulder" / (
            "Scripts/python.exe" if os.name == "nt" else "bin/python")
        if executable.is_file() and os.path.normcase(os.path.abspath(sys.executable)) != os.path.normcase(str(executable)):
            print("[camera] Using MediaPipe environment: %s" % executable, flush=True)
            os.execv(str(executable), [str(executable), "-u", "-X", "faulthandler",
                                     "-m", module, "--camera", "webcam",
                                     "--webcam-index", str(args.webcam_index)])
    config.CAMERA_BACKEND = args.camera
    config.WEBCAM_INDEX = args.webcam_index


def create_camera():
    if config.CAMERA_BACKEND == "csi":
        return IRCamera()
    if config.CAMERA_BACKEND in ("usb-eye", "webcam"):
        return WebcamCamera()
    raise CameraError("Unknown camera backend: %s" % config.CAMERA_BACKEND)


class WebcamCamera:
    """OpenCV USB capture; timestamps describe receipt, not sensor exposure."""

    def __init__(self):
        self.cap = None
        if config.CAMERA_BACKEND == "usb-eye":
            self.width = config.USB_EYE_WIDTH
            self.height = config.USB_EYE_HEIGHT
            self.fps = config.USB_EYE_FPS
        else:
            self.width = config.CAMERA_WIDTH
            self.height = config.CAMERA_HEIGHT
            self.fps = config.CAMERA_FPS

    def start(self):
        import cv2
        try:
            device_path = "/dev/video%d" % config.WEBCAM_INDEX
            if os.name != "nt" and os.path.exists(device_path):
                # Force the native V4L2 backend. CAP_ANY may route UVC devices
                # through FFmpeg or OpenCV's depth-camera plugin and reject a
                # perfectly valid /dev/videoN capture node.
                self.cap = cv2.VideoCapture(device_path, cv2.CAP_V4L2)
            else:
                self.cap = cv2.VideoCapture(config.WEBCAM_INDEX)
            if not self.cap.isOpened():
                raise CameraError(
                    "Could not open USB camera %s (index %d) with OpenCV. "
                    "Check v4l2-ctl --list-devices, camera permissions, and "
                    "whether another application owns the device."
                    % (device_path, config.WEBCAM_INDEX))
            if config.CAMERA_BACKEND == "usb-eye" and config.USB_EYE_FOURCC:
                fourcc = cv2.VideoWriter_fourcc(*config.USB_EYE_FOURCC)
                self.cap.set(cv2.CAP_PROP_FOURCC, fourcc)
            self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, self.width)
            self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, self.height)
            self.cap.set(cv2.CAP_PROP_FPS, self.fps)
            self.cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            reported_fourcc = int(self.cap.get(cv2.CAP_PROP_FOURCC))
            fourcc_text = "".join(chr((reported_fourcc >> (8 * i)) & 0xFF)
                                  for i in range(4)).strip("\x00") or "unknown"
            print("[camera] USB camera index %d; backend %s; format %s; size %.0fx%.0f; "
                  "requested FPS %.1f; reported FPS %.1f; exposure setting %.2f "
                  "(backend units). "
                  "Receive-time timestamps include camera/driver buffering; "
                  "low frame rates may invalidate trials."
                  % (config.WEBCAM_INDEX, self.cap.getBackendName(), fourcc_text,
                     self.cap.get(cv2.CAP_PROP_FRAME_WIDTH),
                     self.cap.get(cv2.CAP_PROP_FRAME_HEIGHT),
                     self.fps, self.cap.get(cv2.CAP_PROP_FPS),
                     self.cap.get(cv2.CAP_PROP_EXPOSURE)), flush=True)
            time.sleep(config.CAMERA_WARMUP_S)
        except Exception as exc:
            self.stop()
            raise CameraError("Webcam initialization failed: %s" % exc) from exc

    def capture(self):
        import cv2
        if self.cap is None:
            raise CameraError("capture() called before start()")
        try:
            ok, frame = self.cap.read()
            timestamp = time.perf_counter()
            if not ok or frame is None or frame.size == 0:
                raise CameraError("Webcam returned no frame")
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
            if config.CAMERA_HFLIP:
                gray = cv2.flip(gray, 1)
            if config.CAMERA_VFLIP:
                gray = cv2.flip(gray, 0)
            self.height, self.width = gray.shape
            return timestamp, np.ascontiguousarray(gray)
        except Exception as exc:
            raise CameraError("Webcam capture failed: %s" % exc) from exc

    def stop(self):
        if self.cap is not None:
            self.cap.release()
            self.cap = None


def _select_camera(cameras, model):
    matches = [index for index, info in enumerate(cameras)
               if model and model.casefold() in str(info.get("Model", "")).casefold()]
    if len(matches) != 1:
        available = ", ".join(
            "%d: %s (%s)" % (index, info.get("Model", "unknown"), info.get("Id", ""))
            for index, info in enumerate(cameras)
        ) or "none"
        raise CameraError(
            "Expected one camera matching %r; found %d. Available cameras: %s. "
            "Check the eye sensor connection/driver and CAMERA_MODEL in eye_tracker/config.py."
            % (model, len(matches), available)
        )
    return matches[0]


def _clock_offset():
    """
    Offset that converts a libcamera SensorTimestamp (CLOCK_BOOTTIME, ns)
    into the time.perf_counter() timebase.

        perf_time = boottime_seconds + offset
    """
    try:
        boot = time.clock_gettime(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError):
        return None
    return time.perf_counter() - boot


class IRCamera:
    """Thin, blocking wrapper around one Picamera2 instance."""

    def __init__(self):
        self.picam2 = None
        self._offset = None
        self._format = config.CAMERA_FORMAT
        self._warned_timestamp = False
        self._logged_capture_metadata = False
        self.width = config.CAMERA_WIDTH
        self.height = config.CAMERA_HEIGHT

    # ------------------------------------------------------------------
    def start(self):
        if not PICAMERA2_AVAILABLE:
            raise CameraError(
                "Picamera2 is not available (%s). Install python3-picamera2."
                % _PICAMERA2_IMPORT_ERROR
            )
        try:
            cameras = Picamera2.global_camera_info()
            camera_index = _select_camera(cameras, config.CAMERA_MODEL)
            selected = cameras[camera_index]
            print("[camera] Selected %s (%s), index %d" % (
                selected.get("Model"), selected.get("Id", ""), camera_index), flush=True)
            self.picam2 = Picamera2(camera_num=camera_index)
        except Exception as exc:
            raise CameraError("Could not open the camera: %s" % exc)

        try:
            cfg = self.picam2.create_video_configuration(
                main={"size": (config.CAMERA_WIDTH, config.CAMERA_HEIGHT),
                      "format": self._format},
                buffer_count=6,
                queue=False,          # always hand us the newest frame
            )
            cfg["transform"] = self._transform()
            self.picam2.configure(cfg)
        except Exception as exc:
            # Fall back to the most portable format if the requested one
            # is not supported by this sensor/libcamera build.
            if self._format != "YUV420":
                self._format = "YUV420"
                cfg = self.picam2.create_video_configuration(
                    main={"size": (config.CAMERA_WIDTH, config.CAMERA_HEIGHT),
                          "format": self._format},
                    buffer_count=6,
                    queue=False,
                )
                cfg["transform"] = self._transform()
                self.picam2.configure(cfg)
            else:
                raise CameraError("Camera configuration failed: %s" % exc)

        self._apply_controls()

        try:
            self.picam2.start()
        except Exception as exc:
            raise CameraError("Camera failed to start: %s" % exc)

        self._offset = _clock_offset()
        time.sleep(config.CAMERA_WARMUP_S)

        # Confirm the real stream geometry (libcamera may align the width).
        try:
            stream_cfg = self.picam2.camera_configuration()["main"]
            self.width, self.height = stream_cfg["size"]
            print("[camera] Stream format=%s size=%sx%s stride=%s target_fps=%s" % (
                stream_cfg.get("format", self._format), self.width, self.height,
                stream_cfg.get("stride", "unknown"), config.CAMERA_FPS), flush=True)
        except Exception:
            pass

    # ------------------------------------------------------------------
    def _transform(self):
        try:
            from libcamera import Transform
            return Transform(hflip=int(config.CAMERA_HFLIP),
                             vflip=int(config.CAMERA_VFLIP))
        except Exception:
            return None

    def _apply_controls(self):
        """Frame rate plus manual exposure/gain (best effort)."""
        ctrls = {}
        if config.CAMERA_FPS > 0:
            dur = int(1_000_000 / config.CAMERA_FPS)
            ctrls["FrameDurationLimits"] = (dur, dur)
        if config.CAMERA_MANUAL_EXPOSURE:
            ctrls["AeEnable"] = False
            ctrls["ExposureTime"] = int(config.CAMERA_EXPOSURE_US)
            ctrls["AnalogueGain"] = float(config.CAMERA_ANALOGUE_GAIN)
        for key, value in list(ctrls.items()):
            try:
                self.picam2.set_controls({key: value})
            except Exception:
                # Not every control exists on every sensor/driver combination.
                ctrls.pop(key, None)

    # ------------------------------------------------------------------
    def capture(self):
        """
        Grab one frame.

        Returns (timestamp_perf_counter_seconds, grayscale_uint8_array).
        Raises CameraError on an unrecoverable capture failure.
        """
        if self.picam2 is None:
            raise CameraError("capture() called before start()")

        try:
            request = self.picam2.capture_request()
        except Exception as exc:
            raise CameraError("Frame capture failed: %s" % exc)

        try:
            array = request.make_array("main")
            metadata = request.get_metadata()
            # Own a tightly packed grayscale copy before libcamera can reuse
            # this request's buffer at the next 120 FPS capture.
            gray = self._to_gray(array).copy(order="C")
        finally:
            request.release()

        recv_time = time.perf_counter()
        if not self._logged_capture_metadata:
            print("[camera] First frame exposure_us=%s analogue_gain=%s "
                  "frame_duration_us=%s" % (
                      metadata.get("ExposureTime", "unknown"),
                      metadata.get("AnalogueGain", "unknown"),
                      metadata.get("FrameDuration", "unknown")), flush=True)
            self._logged_capture_metadata = True
        timestamp = self._frame_timestamp(metadata, recv_time)
        return timestamp, gray

    def _frame_timestamp(self, metadata, recv_time):
        if config.CAMERA_USE_SENSOR_TIMESTAMP and self._offset is not None:
            sensor_ns = metadata.get("SensorTimestamp")
            if sensor_ns:
                ts = sensor_ns / 1e9 + self._offset
                # Sanity: must be in the recent past relative to reception.
                if -0.001 <= (recv_time - ts) <= 0.5:
                    return ts
                if not self._warned_timestamp:
                    print("[camera] SensorTimestamp out of range, "
                          "using receive time instead.")
                    self._warned_timestamp = True
        return recv_time

    def _to_gray(self, array):
        """Extract a single-channel uint8 image from whatever we were given."""
        if array.ndim == 2:
            # YUV420 arrives as (H*3/2, W); the first H rows are the Y plane.
            if array.shape[0] >= self.height * 3 // 2 and self._format == "YUV420":
                return np.ascontiguousarray(array[: self.height, : self.width])
            return np.ascontiguousarray(array[: self.height, : self.width])
        if array.ndim == 3:
            # RGB888/BGR888 or XBGR8888 - the mono sensor replicates channels.
            return np.ascontiguousarray(array[: self.height, : self.width, 0])
        raise CameraError("Unexpected frame shape %s" % (array.shape,))

    # ------------------------------------------------------------------
    def stop(self):
        if self.picam2 is not None:
            try:
                self.picam2.stop()
            except Exception:
                pass
            try:
                self.picam2.close()
            except Exception:
                pass
            self.picam2 = None

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.stop()
        return False

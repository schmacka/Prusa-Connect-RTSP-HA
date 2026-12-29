"""Runs main.py for one frame with a fake camera and a fake Prusa server.

Needs opencv-python-headless and requests: python -m unittest discover tests
"""
import os
import runpy
import unittest
from pathlib import Path
from unittest import mock

import cv2
import numpy as np

MAIN = Path(__file__).parent.parent / "prusa_connect_rtsp" / "main.py"


def upload_one_frame(frame, interval):
    """Returns (url, body, headers, seconds slept before the next frame)."""
    env = {"RTSP_URL": "rtsp://test", "TOKEN": "t" * 20, "FINGERPRINT": "f" * 40,
           "UPLOAD_INTERVAL": str(interval)}
    camera = mock.Mock()
    camera.read.return_value = (True, frame)
    response = mock.Mock(status_code=200, text='{"status":"OK"}')
    with mock.patch.dict(os.environ, env, clear=True), \
         mock.patch("cv2.VideoCapture", return_value=camera), \
         mock.patch("requests.Session.put", return_value=response) as put, \
         mock.patch("time.sleep", side_effect=KeyboardInterrupt) as sleep:
        runpy.run_path(str(MAIN))
    return put.call_args.args[0], put.call_args.kwargs["data"], put.call_args.kwargs["headers"], sleep.call_args.args[0]


class UploadTest(unittest.TestCase):
    def test_small_frame_is_sent_unchanged_to_the_camera_service(self):
        frame = np.zeros((720, 1280, 3), np.uint8)
        url, body, headers, _ = upload_one_frame(frame, 30)
        self.assertEqual(url, "https://camera-service.prusa3d.com/v1/snapshot")
        self.assertEqual(body, cv2.imencode(".jpg", frame)[1].tobytes())
        self.assertEqual(headers["content-length"], str(len(body)))
        self.assertTrue(headers["user-agent"])

    def test_oversized_frames_are_shrunk_below_1_mb(self):
        noise = np.random.default_rng(0)
        for height, width in ((2160, 3840), (1080, 1920), (2560, 1440)):
            with self.subTest(width=width):
                frame = noise.integers(0, 256, (height, width, 3), np.uint8)
                _, body, headers, _ = upload_one_frame(frame, 10)
                self.assertLessEqual(len(body), 1_000_000)
                self.assertEqual(headers["content-length"], str(len(body)))
                self.assertIsNotNone(cv2.imdecode(np.frombuffer(body, np.uint8), cv2.IMREAD_COLOR))

    def test_interval_is_at_least_10_seconds(self):
        frame = np.zeros((72, 128, 3), np.uint8)
        self.assertEqual(upload_one_frame(frame, 5)[3], 10)
        self.assertEqual(upload_one_frame(frame, 30)[3], 30)


if __name__ == "__main__":
    unittest.main()

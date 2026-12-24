"""A worker process with the real protocol and signal processing, and a fake model."""

from __future__ import annotations

import os

import numpy as np

from runtime.workers.vc_host import server
from runtime.workers.vc_host.converters import WindowedStream


class _Request:
    def set_audio(self, samples: np.ndarray, rate: int) -> None:
        self.audio = samples, rate

    def close(self) -> None:
        pass


class _Session:
    """Returns the speech at half its level. Very loud speech makes the process end, like a native crash."""

    def run(self, request: _Request):
        samples, rate = request.audio
        if np.abs(samples).max() > 0.9:
            os._exit(3)
        return samples * 0.5, rate


class FakeHost:
    def __init__(self, library, model, settings, backends) -> None:
        if not model.read_bytes():
            raise ValueError("the model file is empty")
        # A native library may print. This must not reach the message pipe.
        os.write(1, b"native library banner\n")
        self.settings, self.backend = settings, backends[0]

    def open(self, _conditioning, input_rate):
        stream = WindowedStream(_Session(), _Request(), self.settings, input_rate)
        stream.warm_up()
        return stream

    def close(self) -> None:
        pass


if __name__ == "__main__":
    server.VcWorker.__init__.__defaults__ = (FakeHost,)
    server.main()

"""Select the Linux inference device and keep one audio model resident."""

import gc
import logging
import os
import sys
from functools import cache, wraps
from threading import Lock


_resident = {}
_lock = Lock()


def cuda_requested() -> bool:
    device = os.environ.get("VOICE_DEVICE", "cpu")
    if device not in ("cpu", "cuda"):
        raise ValueError(f"Недопустимое VOICE_DEVICE={device!r}. Укажите cpu или cuda.")
    return device == "cuda"


@cache
def check_cuda() -> None:
    import mlx.core as mx

    if not mx.cuda.is_available() or mx.device_count(mx.gpu) == 0:
        raise RuntimeError("MLX не видит CUDA. Проверьте драйвер NVIDIA и доступ контейнера к GPU.")
    mx.eval(mx.arange(16, stream=mx.gpu))
    logging.info("MLX CUDA: %s", mx.device_info(mx.gpu)["device_name"])


def cache_model(loader):
    if sys.platform != "linux":
        return cache(loader)

    @wraps(loader)
    def load():
        import mlx.core as mx

        with _lock:
            if cuda_requested():
                check_cuda()
                mx.set_default_device(mx.gpu)
            else:
                mx.set_default_device(mx.cpu)
                mx.disable_compile()
            if loader not in _resident:
                # Drop the previous weights before allocating the next model.
                _resident.clear()
                gc.collect()
                mx.clear_cache()
                _resident[loader] = loader()
            return _resident[loader]

    return load

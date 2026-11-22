"""Cache one resident audio model on memory-constrained Linux CPU workers."""

import gc
import sys
from functools import cache, wraps
from threading import Lock


_resident = {}
_lock = Lock()


def cache_model(loader):
    if sys.platform != "linux":
        return cache(loader)

    @wraps(loader)
    def load():
        import mlx.core as mx

        with _lock:
            mx.set_default_device(mx.cpu)
            if loader not in _resident:
                # Drop the previous weights before allocating the next model.
                _resident.clear()
                gc.collect()
                mx.clear_cache()
                mx.disable_compile()
                _resident[loader] = loader()
            return _resident[loader]

    return load

"""Compatibility facade for ffmpeg helpers."""

import sys

from ..simple_runtime import ffmpeg as _impl

sys.modules[__name__] = _impl

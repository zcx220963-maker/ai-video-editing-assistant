"""Compatibility facade for voice generation and mixing."""

import sys

from ..simple_runtime import voice as _impl

sys.modules[__name__] = _impl

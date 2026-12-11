"""Compatibility facade for background-music mixing."""

import sys

from ..simple_runtime import mix as _impl

sys.modules[__name__] = _impl

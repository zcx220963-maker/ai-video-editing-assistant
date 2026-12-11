"""Compatibility facade for the showrunner runtime implementation."""

import sys

from ..simple_runtime import showrunner as _impl

sys.modules[__name__] = _impl

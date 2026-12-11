"""Compatibility facade for persisted simple-film projects."""

import sys

from ..simple_runtime import project as _impl

sys.modules[__name__] = _impl

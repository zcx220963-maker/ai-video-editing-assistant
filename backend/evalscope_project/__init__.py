"""EvalScope External Agent Bridge integration for this project."""

from .runner import (
    EvalScopeDependencyError,
    ensure_project_runner_registered,
    runner_name,
)

__all__ = [
    "EvalScopeDependencyError",
    "ensure_project_runner_registered",
    "runner_name",
]

"""Which Task environment an Agent image was built on, and whether a dataset's Tasks fit it.

An Agent built for an uploaded Harbor dataset records that dataset's environment digest
(`config.environment_digest`); every other Agent, and every other dataset, has none (the
template's own environment, e.g. SmolDataEnvs). A Task only runs in the environment it was
written for, so runs and evals require the digests to match.
"""

from __future__ import annotations

from typing import Any

from ..core.errors import AppError


def of_agent(config: dict[str, Any] | None) -> str | None:
    return (config or {}).get("environment_digest")


def of_dataset(environment: dict[str, Any] | None) -> str | None:
    return (environment or {}).get("digest")


def require_match(agent_config: dict[str, Any] | None, *datasets: Any) -> None:
    """`datasets`: Dataset rows (or anything with `.name` and `.environment`)."""
    want = of_agent(agent_config)
    for d in datasets:
        if d is not None and of_dataset(d.environment) != want:
            raise AppError(
                "task_environment.mismatch",
                f"dataset {d.name} was written for another Task environment than this Agent's",
                detail={"dataset": d.name},
            )

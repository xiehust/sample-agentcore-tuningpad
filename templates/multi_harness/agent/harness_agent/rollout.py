"""One rollout: stage the Task, run the Harness, then run the Verifier and score.

The Harness cannot see or influence the Verifier:
- it runs as its own unprivileged user (HARNESS_USER); this process (root) and the
  Verifier's directories are not its own, so it can read neither the agent's environment
  (AWS credentials) nor write /tests or /logs;
- `task.toml` (the expected answer is in the Verifier's env) is only read into memory;
- after it exits, every process of its user is killed, /tests and /logs are cleared, and
  only then is the Verifier downloaded and run, with a fresh HOME and no user site-packages.
Each AgentCore session is its own microVM; directories are still cleared first.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import signal
import subprocess
import tempfile
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import claude_code, codex, mini_swe_agent, opencode, reward
from .procenv import base_env

HARNESSES = {h.NAME: h for h in (claude_code, opencode, mini_swe_agent, codex)}
HARNESS_USER = "harness"
DEFAULT_HARNESS_TIMEOUT_S = 1200.0
# TuningPad's smoke waits 600s per rollout; leave room for staging and the Verifier
SMOKE_HARNESS_TIMEOUT_S = 300.0
DEFAULT_VERIFIER_TIMEOUT_S = 120.0
# A multi-reward Verifier (reward.json) is read by its only score, else by the first of
# these names; scores are never combined, since any weighting becomes the objective.
REWARD_KEYS = ("correctness", "reward")


class HarnessUnavailable(RuntimeError):
    """The payload names a Harness this Agent image does not contain."""


@dataclass(frozen=True)
class Paths:
    workdir: Path  # the Harness's cwd; the Task asks for /workdir/answer.txt
    inputs: Path  # the Task's input files (/home/user/input)
    tests: Path  # the Verifier, staged after the Harness exits (/tests)
    logs: Path  # the Verifier writes logs/verifier/reward.txt (/logs)


CONTAINER_PATHS = Paths(
    workdir=Path("/workdir"),
    inputs=Path("/home/user/input"),
    tests=Path("/tests"),
    logs=Path("/logs"),
)


@dataclass(frozen=True)
class Completed:
    returncode: int | None  # None: killed at the timeout
    stdout: str
    stderr: str


Run = Callable[..., Completed]


def run_process(
    cmd: list[str],
    *,
    env: dict,
    cwd: Path,
    stdin: str,
    timeout: float,
    user: str | None = None,
) -> Completed:
    """Run in its own process group so a timeout also kills whatever it spawned; with
    `user`, drop to that user first (this process runs as root in the Agent image)."""
    if user:
        cmd = ["setpriv", f"--reuid={user}", f"--regid={user}", "--init-groups", *cmd]
    proc = subprocess.Popen(
        cmd,
        env=env,
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(stdin, timeout=timeout)
        return Completed(proc.returncode, out, err)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, err = proc.communicate()
        return Completed(None, out, err)


def write_root_file(path: Path, content: str) -> None:
    """A Harness config: written by root, readable (not writable) by the Harness user."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(0o644)


def read_text_or_empty(path: Path) -> str:
    try:
        return path.read_text()
    except OSError:
        return ""


def kill_user_processes(user: str) -> None:
    """Whatever the Harness left behind (detached or not) must not outlive it."""
    subprocess.run(["pkill", "-KILL", "-u", user], check=False)


def _clear(*dirs: Path) -> None:
    for d in dirs:
        d.mkdir(parents=True, exist_ok=True)
        for child in d.iterdir():
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()


def _pick_harness(payload: dict[str, Any], installed: list[str]):
    name = payload.get("harness") or (installed[0] if len(installed) == 1 else None)
    if name not in installed or name not in HARNESSES:
        raise HarnessUnavailable(f"harness {name!r} is not installed (have {installed})")
    return HARNESSES[name]


def _verifier_reward(paths: Paths) -> float | None:
    """Harbor's convention: reward.json (named scores) takes precedence over reward.txt."""
    out = paths.logs / "verifier"
    try:
        scores = json.loads((out / "reward.json").read_text())
    except (OSError, ValueError):
        scores = None
    if scores is not None:
        if not isinstance(scores, dict):
            return None
        if len(scores) == 1:
            value = next(iter(scores.values()))
        else:
            value = next((scores[k] for k in REWARD_KEYS if k in scores), None)
        return _finite(value)
    try:
        return _finite((out / "reward.txt").read_text().strip())
    except OSError:
        return None


def _finite(value: Any) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def run_rollout(
    payload: dict[str, Any],
    *,
    params: dict[str, Any],
    paths: Paths,
    read: Callable[[str], bytes],
    fetch_tree: Callable[[str, Path], None],
    run: Run,
    kill_user: Callable[[str], None],
    region: str,
    write_file: Callable[[Path, str], None] = write_root_file,
    read_output: Callable[[Path], str] = read_text_or_empty,
) -> dict[str, Any]:
    config = payload["_config"]
    harness = _pick_harness(payload, params.get("harnesses") or [claude_code.NAME])
    task_uri = payload["task_uri"]
    instruction = read(f"{task_uri}instruction.md").decode()
    task = tomllib.loads(read(f"{task_uri}task.toml").decode())

    _clear(paths.workdir, paths.inputs, paths.tests, paths.logs)
    if payload.get("input_uri"):  # uploaded Harbor Tasks may have no input files
        fetch_tree(payload["input_uri"], paths.inputs)

    smoke = bool(config.get("smoke"))
    launch = harness.build(
        instruction,
        config,
        region=region,
        max_turns=int(params["harness_max_turns"]),
        # the Bedrock model a Harness switches to in the smoke test (template param)
        smoke_model=params[getattr(harness, "SMOKE_MODEL_PARAM", "smoke_bedrock_model")],
    )
    for path, content in launch.files.items():
        write_file(path, content)
    agent_timeout = (task.get("agent") or {}).get("timeout_sec") or DEFAULT_HARNESS_TIMEOUT_S
    cap = SMOKE_HARNESS_TIMEOUT_S if smoke else DEFAULT_HARNESS_TIMEOUT_S
    done = run(
        launch.cmd,
        env=launch.env,
        cwd=paths.workdir,
        stdin=launch.stdin,
        timeout=min(float(agent_timeout), cap),
        user=HARNESS_USER,
    )
    kill_user(HARNESS_USER)
    report = read_output(launch.output_file) if launch.output_file else done.stdout
    parsed = harness.parse(report)
    answer = paths.workdir / "answer.txt"
    answered = answer.is_file() and not answer.is_symlink() and answer.stat().st_size > 0

    # The Harness is gone: discard anything it put where the Verifier runs, then stage it.
    _clear(paths.tests, paths.logs)
    fetch_tree(f"{task_uri}tests/", paths.tests)
    verifier = task.get("verifier") or {}
    with tempfile.TemporaryDirectory(prefix="verifier-home-") as home:
        verifier_env = {
            **base_env(home),
            "PYTHONNOUSERSITE": "1",
            # test.sh may `pip install` what the image already has; never reach for PyPI
            "PIP_NO_INDEX": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            **{k: str(v) for k, v in (verifier.get("env") or {}).items()},
        }
        run(
            ["bash", str(paths.tests / "test.sh")],
            env=verifier_env,
            cwd=paths.workdir,
            stdin="",
            timeout=float(verifier.get("timeout_sec") or DEFAULT_VERIFIER_TIMEOUT_S),
        )
    verifier_reward = _verifier_reward(paths)
    score = reward.score(
        verifier_reward,
        parsed.tool_calls,
        cap=float(params["tool_bonus_cap"]),
        budget=int(params["tool_call_budget"]),
    )
    if verifier_reward is None:
        stop_reason = "verifier_no_result"
    elif smoke and not answered and not parsed.warning and parsed.tool_calls == 0:
        # smoke proves the wiring: a Harness that never acted did not reach the model
        score, stop_reason = None, "harness_no_answer"
    else:
        stop_reason = "harness_timeout" if done.returncode is None else "completed"
    warning = parsed.warning
    if smoke and not answered and not warning and parsed.tool_calls:
        # the Harness ran tools but the (weak) smoke model wrote no answer: show, not fail
        warning = f"no answer written after {parsed.tool_calls} tool calls"
    out: dict[str, Any] = {
        "reward": score,
        "harness": harness.NAME,
        # the toolkit's rollout result takes numeric metrics only: omit what is unknown
        "metrics": {
            "tool_calls": parsed.tool_calls,
            "correct": int(verifier_reward is not None and verifier_reward >= 1.0),
            **({"verifier_reward": verifier_reward} if verifier_reward is not None else {}),
        },
        "stop_reason": stop_reason,
    }
    if warning:
        out["warning"] = warning
    return out

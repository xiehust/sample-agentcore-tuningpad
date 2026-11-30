# AGENTS.md — TuningPad

TuningPad is a no-code web console for agentic RL on AWS: a FastAPI control plane (`backend/`) plus a React console (`frontend/`) that drive CloudFormation, SageMaker HyperPod (EKS), Bedrock AgentCore, S3, ECR and CodeBuild. Training is verl GRPO as a RayJob; agents use agentcore-rl-toolkit from the fixed Git URL and full SHA declared in `backend/pyproject.toml`, not a sibling checkout. See `README.md` for the product workflow.

## Commands

```bash
make install          # backend: uv sync · frontend: npm install
./start.py            # backend :8100 + console :5180 (state in .run/)
./stop.sh
make backend          # uvicorn --reload only
make frontend         # vite dev only
make verify           # the quality gate — must pass before work is done
```

`make verify` (`scripts/verify.sh`) runs: ruff check + ruff format --check, pytest (`-n auto`), syntax checks for `start.py`/`stop.sh`/`cluster_assets/*.sh`/`trainer_image/*.sh`, eslint, `tsc --noEmit && vite build`, and `scripts/i18n_check.py` (en / zh-CN key parity; `--strict` also scans for hardcoded strings).

Single checks: `cd backend && uv run pytest tests/test_runs.py -q`, `cd frontend && npm run typecheck`.

## Layout

```
backend/app/
  main.py            create_app(start_background=...)
  core/              config (pydantic-settings, YAML + TUNINGPAD_* env), db (SQLAlchemy/SQLite),
                     auth, errors (AppError envelope), aws/k8s client factories
  jobs/engine.py     staged pipeline engine + reconcilers
  pipelines/         stage definitions per job type: setup, cluster, agent, dataset, trainer, run, serving
  services/          domain logic used by routers and pipelines
  routers/           FastAPI routes (thin)
  render/train.py    verl Hydra overrides / RayJob rendering
  catalog/           model + P-family instance catalogs
  planner.py         FSDP/Megatron, full/LoRA, TP/CP/EP planning
  metrics/verl_log.py
backend/tests/       hermetic pytest suite (conftest.py)
frontend/src/        v2/ shell + ui kit, pages/, components/, lib/api.ts, locales/{en,zh-CN}/common.json
templates/           agent templates (template.yaml + agent/ overlay)
trainer_image/       trainer Dockerfile + CodeBuild buildspec
cluster_assets/      guardian.py (in-cluster CronJob), pinned AWS LBC IAM policy
config/              tuningpad.example.yaml (real tuningpad.yaml is gitignored)
data/, .run/         local runtime state — gitignored, never commit
```

## Conventions

Backend
- Python 3.12, ruff line length 100, rules `E F I W UP B`. Dependencies are pinned to exact versions (`==`); keep it that way. Manage with `uv`, not pip.
- Always create AWS/K8s clients via `app.core.aws.client(...)` and `app.core.k8s.*`, never `boto3.client` directly. Tests swap these factories.
- Tag every AWS resource TuningPad creates with `aws.tags()` / `aws.tag_map()`.
- Raise `AppError` / `NotFound` / `Conflict` (`app/core/errors.py`) with a stable dotted `code`. The console localizes `apiErrors.<code>`, so a new user-facing code needs a key in both locale files.
- Pipeline stages (`pipelines/*`, registered with `jobs.engine.register`) must be idempotent: inspect real AWS/K8s state before acting, so a restarted backend can re-run the first unfinished stage. Persist data for later stages in `ctx.context`.
- Keep routers thin and put logic in `services/`.
- Toolkit consumers use `services/toolkit_source.py`: inspect is read-only; resolve fetches only on actual cold-cache use into `<data_dir>/cache/toolkit/<full_sha>`. This source cache is separate from uv's install/build cache; `uv build` may still need network. Build/import helpers from tracked private copies, not the shared source. Optional `toolkit_path` accepts only a clean checkout of the same repository and SHA; dirty trees/editable installs fail without fallback. This migration never automatically updates existing cloud images/runtimes; later user operations may invoke the existing build flow.
- New clusters use the HyperPod quick-setup templates vendored in `cluster_assets/hyperpod_setup/` (`PIN.json` = upstream commit + SHA-256 per file), published to the project bucket by `services/hyperpod_setup.py`. Bump only with `scripts/sync_hyperpod_setup.py --commit <sha> --lifecycle-commit <sha>` after reviewing the upstream diff. HyperPod nodes get pod IPs from one ENI (`ml.m5.2xlarge` = 14 pods, all used by the quick-setup add-ons), so the system node is `ml.m5.4xlarge`; after a bump, check the system node still has room for KubeRay, the LBC and the guardian. Lambda zips still come from the official bucket.
- The pinned toolkit is the `xiehust` fork kept as awslabs main plus the `require_registered_sessions` guard (awslabs PR #250), the `override_client_sampling` gateway flag (awslabs PR #251), agent-loop training metrics per `data_source` (awslabs PR #252) and the gateway's Responses adapter (awslabs PR #254); v0.2 agent contract: `AgentCoreRuntimeApp`, `_config`, scalar `reward`. Once all four merge, pin awslabs instead. TuningPad-only fixes live in `trainer_image/patches/` and are applied with `patch --forward` at image build; when bumping the SHA, drop any patch upstream now contains (the build fails otherwise).

Tests
- `tests/conftest.py` isolates every test: temp data dir, SQLite, and AWS/K8s factories that raise on use. Stub clients explicitly (`StubClient`). Tests must never touch real AWS or Kubernetes.
- Add or adjust tests alongside backend changes.

Frontend
- React 18 + TypeScript + Vite, react-router, i18next. No UI framework; use the `v2/` kit (`ui.tsx`, `v2.css`) that follows the sample-agentcore-launchpad V2 style.
- All backend calls go through `lib/api.ts` (`request` → `ApiError`). Don't call `fetch` elsewhere.
- No hardcoded user-facing text: use `t()` and add every key to both `locales/en/common.json` and `locales/zh-CN/common.json`.

## Safety

- This tool provisions billable GPU capacity. Do not run anything against a real AWS account (start.py with real credentials, CloudFormation, HyperPod scale-up, CodeBuild) unless the user asks for it. Keep the cost guardrails intact: guardian CronJob, `activeDeadlineSeconds` on RayJobs, explicit cost confirmation before any GPU scale-up.
- Don't weaken network/auth boundaries: the loopback-only default without `TUNINGPAD_PASSWORD`, gateway (18765) and vLLM (8000) reachable only from the AgentCore SG, `require_registered_sessions`, and IRSA scoping.
- Never commit `config/tuningpad.yaml`, `data/` or `.run/`.

## Agent skills

### Issue tracker

Issues live in GitHub Issues for `xiehust/sample-agentcore-tuningpad`, via the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

Default five-role vocabulary (`needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`). See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: `GLOSSARY.md` and `docs/adr/` at the repo root, created on demand. See `docs/agents/domain.md`.

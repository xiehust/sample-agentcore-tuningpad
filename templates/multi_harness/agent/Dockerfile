# multi_harness rollout Agent (linux/arm64), layered on the Task environment: TuningPad builds
# the environment's Dockerfile (environment/, or an uploaded Harbor dataset's) as the stage
# tp_environment and this folder as the build context tp_agent. The environment must be
# Debian/Ubuntu-based with python3 >= 3.11; the Agent runs from its own venv (/opt/tp), so the
# environment's python, which the Harness and the Verifier use, stays as the Tasks expect.
# Nothing is installed at rollout time: training runtimes may have no internet access.
FROM tp_environment
USER root
ARG NODE_VERSION=26.13.1
ARG NODE_SHA256=89e1853138db51e8b82d3e98ba9c0d3f2956a28e5e55ea1b7e12d25aae92d5dd
ENV PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1 \
    DEBIAN_FRONTEND=noninteractive LANG=C.UTF-8
RUN command -v apt-get >/dev/null \
      || { echo "TuningPad: the Task environment must be Debian/Ubuntu-based (apt-get)" >&2; exit 1; } \
    && python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' \
      || { echo "TuningPad: the Task environment needs python3 >= 3.11" >&2; exit 1; }
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl git xz-utils libatomic1 procps util-linux passwd \
    && (python3 -m venv /opt/tp || { apt-get install -y --no-install-recommends python3-venv \
         && python3 -m venv /opt/tp; }) \
    && rm -rf /var/lib/apt/lists/*
# Node installs the npm Harnesses (Claude Code and OpenCode ship native linux-arm64 binaries)
RUN curl -fsSLo /tmp/node.tar.xz \
      "https://nodejs.org/dist/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-arm64.tar.xz" \
    && echo "${NODE_SHA256}  /tmp/node.tar.xz" | sha256sum -c - \
    && tar -xJf /tmp/node.tar.xz -C /opt \
    && mv "/opt/node-v${NODE_VERSION}-linux-arm64" /opt/node && rm /tmp/node.tar.xz
ENV PATH=/opt/node/bin:$PATH
COPY --from=tp_agent dist/ /tmp/tp-dist/
# [server] = bedrock-agentcore (AgentCoreRuntimeApp, boto3)
RUN /opt/tp/bin/pip install "$(ls /tmp/tp-dist/agentcore_rl_toolkit-*.whl)[server]" \
    && rm -rf /tmp/tp-dist
WORKDIR /app
COPY --from=tp_agent rl_app.py tp_config.json /app/
COPY --from=tp_agent harness_agent /app/harness_agent
# Only the Harnesses selected for this Agent, at the versions pinned in install.py
RUN cd /app && /opt/tp/bin/python -m harness_agent.install /app/tp_config.json
# The agent runs as root and starts each Harness as the unprivileged `harness` user (which
# Claude Code also needs for --dangerously-skip-permissions). The Harness owns only /workdir
# and its HOME; it can read the inputs but not write /tests or /logs, where the Verifier runs.
RUN (id -u harness >/dev/null 2>&1 || useradd -m -d /home/harness -s /bin/bash harness) \
    && mkdir -p /workdir /home/user/input /tests /logs \
    && chown harness:harness /workdir \
    && chmod 755 /home/user /home/user/input /tests /logs
EXPOSE 8080
ENTRYPOINT []
CMD ["/opt/tp/bin/python", "-m", "rl_app"]

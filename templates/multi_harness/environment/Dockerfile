# The SmolDataEnvs Task environment (savatar101/env-data-agent-train:base, amd64-only, unpinned
# packages) rebuilt for arm64 with pinned versions. Agents built for an uploaded Harbor
# dataset use that dataset's environment instead; agent/Dockerfile is layered on either.
FROM python:3.12-slim-trixie
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
# plotly is named in the Task instructions, so it is included
RUN pip install pandas==3.1.1 numpy==2.5.5 matplotlib==3.11.2 seaborn==0.13.2 \
      scipy==1.18.1 scikit-learn==1.9.1 statsmodels==0.15.0 tabulate==0.10.0 \
      plotly==7.2.0 math-verify==0.9.0

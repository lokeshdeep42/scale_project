# Hugging Face Space (Docker SDK) wrapper for the Starr claims copilot.
# The Space repository only needs this file and README.md: the application is cloned from the public GitHub repo at build time.
# Rebuild the Space (Settings > Factory rebuild) to pick up new commits, or pin a commit with the REPO_REF build variable.
FROM python:3.12-slim

ARG REPO_URL=https://github.com/lokeshdeep42/scale_project.git
ARG REPO_REF=main

RUN apt-get update \
 && apt-get install -y --no-install-recommends git libgl1 libglib2.0-0 \
 && rm -rf /var/lib/apt/lists/*

# Spaces run the container as uid 1000
RUN useradd -m -u 1000 user
USER user
ENV HOME=/home/user PATH=/home/user/.local/bin:$PATH

WORKDIR /home/user/app
RUN git clone --depth 1 --branch "$REPO_REF" "$REPO_URL" . \
 && pip install --no-cache-dir -r requirements.txt

# Runtime configuration (secrets CORE_USER / CORE_PASSWORD are set in the Space settings, never here)
ENV ENABLE_EVAL_HOOK=1 \
    COPILOT_DATA_DIR=/home/user/data \
    COPILOT_WORKERS=2 \
    LLM_PROVIDER=none \
    PYTHONUNBUFFERED=1
RUN mkdir -p /home/user/data

EXPOSE 7860
CMD ["python", "-m", "uvicorn", "copilot.main:app", "--host", "0.0.0.0", "--port", "7860", "--proxy-headers", "--forwarded-allow-ips=*"]

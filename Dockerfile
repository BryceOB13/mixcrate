FROM python:3.12-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir ".[web,analysis,download]"
RUN useradd --create-home mix && mkdir -p /data/library /data/crates && chown -R mix /data
COPY --chown=mix examples/config.docker.yaml /data/mixcrate.yaml
USER mix
WORKDIR /data
EXPOSE 8765
ENTRYPOINT ["mixcrate"]
CMD ["web", "--host", "0.0.0.0"]

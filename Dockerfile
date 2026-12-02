# syntax=docker/dockerfile:1
FROM --platform=$BUILDPLATFORM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS fetch
ARG TARGETARCH
RUN python - "${TARGETARCH}" <<'PY'
import hashlib
import io
import shutil
import sys
import tarfile
from pathlib import Path
from urllib.request import urlopen

version = "0.173.0"
architecture, checksum = {
    "amd64": ("x86_64", "9f2e6e3cc1979d74c262aab702db9c1140d3c7480594e7bc02955544ccd24619"),
    "arm64": ("aarch64", "a85c2cbc13783d191e1828c2474e86099a6d9350dddff42aa5fd88b6d07c39cc"),
}[sys.argv[1]]
asset = f"codex-{architecture}-unknown-linux-musl"
url = f"https://github.com/openai/codex/releases/download/rust-v{version}/{asset}.tar.gz"
with urlopen(url, timeout=45) as response:
    data = response.read()
if hashlib.sha256(data).hexdigest() != checksum:
    raise ValueError("Codex release asset checksum mismatch")
with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
    member = next(member for member in archive if Path(member.name).name == asset and member.isfile())
    with archive.extractfile(member) as binary, open("/codex", "wb") as output:
        shutil.copyfileobj(binary, output)
Path("/codex").chmod(0o755)
Path("/seed/.codex").mkdir(parents=True, mode=0o700)
Path("/seed/.codex/config.toml").write_text('cli_auth_credentials_store = "file"\nforced_login_method = "chatgpt"\n')
Path("/seed").chmod(0o700)
if not Path("/usr/share/zoneinfo/Asia/Taipei").is_file():
    raise RuntimeError("Python base image is missing the time zone database")
PY

FROM python:3.12-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64
LABEL org.opencontainers.image.source="https://github.com/coffee522/codex-pulse" \
      org.opencontainers.image.title="CodexPulse" \
      org.opencontainers.image.licenses="MIT"
ENV TZ=Asia/Taipei \
    HOME=/var/lib/codexpulse \
    CODEX_HOME=/var/lib/codexpulse/.codex \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1
COPY --from=fetch /codex /usr/local/bin/codex
COPY --from=fetch --chown=10001:10001 --chmod=0700 /seed/ /var/lib/codexpulse/
WORKDIR /app
COPY codexpulse.py /app/codexpulse.py
USER 10001:10001
CMD ["python", "/app/codexpulse.py"]

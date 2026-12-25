# The recognition service, with one pinned program: Claude Code's own Linux build, as npm publishes it. No sign-in is in here.
# From the repository root:  docker build -f apps/kitchen_scale_recognition/Dockerfile -t kitchen-scale-recognition .
FROM python:3.14-slim-bookworm@sha256:b295aff0442bf828c71e01c8e6f4eab2076635fd84acc31099132efda6baffb7
WORKDIR /app
# arm64 only, like the Mini: another architecture has another file and another hash, and stops the build here.
RUN printf '%s\n' \
      'import base64, hashlib, subprocess, tarfile, urllib.request' \
      'arch = subprocess.check_output(["dpkg", "--print-architecture"], text=True).strip()' \
      'assert arch == "arm64", "only the arm64 build is pinned"' \
      'name, version = "claude-code-linux-arm64", "2.1.358"' \
      'wanted = "Ygp6cwBQruDgABJMGuNqU9vzBke06TY2XnS6TWr+7LgQfiKSBwqrrTFmKCICdVQRZIw1+Z8OToxAMqvUq+caEg=="' \
      'path, digest = "/tmp/claude.tgz", hashlib.sha512()' \
      'with urllib.request.urlopen(f"https://registry.npmjs.org/@anthropic-ai/{name}/-/{name}-{version}.tgz", timeout=300) as got, open(path, "wb") as out:' \
      '    while part := got.read(1 << 20): digest.update(part); out.write(part)' \
      'assert base64.b64encode(digest.digest()).decode() == wanted, "not the file we checked"' \
      'with tarfile.open(path) as packed:' \
      '    found = [m for m in packed.getmembers() if m.isfile() and m.name.split("/")[-1] == "claude"]' \
      '    assert len(found) == 1, [m.name for m in packed.getmembers()]' \
      '    with packed.extractfile(found[0]) as source, open("/opt/claude", "wb") as out:' \
      '        while part := source.read(1 << 20): out.write(part)' > /tmp/fetch.py \
    && python -B /tmp/fetch.py && chmod 755 /opt/claude && rm /tmp/claude.tgz /tmp/fetch.py
RUN printf '#!/bin/sh\nexport DISABLE_UPDATES=1 CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1\nexec /opt/claude "$@"\n' > /usr/local/bin/claude \
    && chmod 755 /usr/local/bin/claude
# The packages exactly as uv.lock pins them, with their hashes, and ours from this same commit. uv is pinned too and removed again.
COPY packages/ai_workflow_engine/ packages/ai_workflow_engine/
COPY packages/ai_workflow_tools/ packages/ai_workflow_tools/
COPY apps/kitchen_scale_recognition/ apps/kitchen_scale_recognition/
RUN printf 'uv==0.14.0 --hash=sha256:48006965143d897c13ea391911db5611305bddbfb87cd3703ee5ffe72515a471 --hash=sha256:db600d1278ae358b79cad74f956e1e147a9d234303dbf67c2749bb9f0446bb66\n' > /tmp/uv.txt \
    && pip install --no-cache-dir --require-hashes -r /tmp/uv.txt \
    && UV_PROJECT_ENVIRONMENT=/usr/local uv sync --project apps/kitchen_scale_recognition --frozen --inexact --no-dev --no-editable --no-cache --no-python-downloads \
    && pip uninstall -y uv && rm -r /tmp/uv.txt packages
USER 10001:10001
# Claude writes small files of its own to HOME; nothing in them has to last. /tmp is the pod's scratch folder.
ENV HOME=/tmp/home PYTHONDONTWRITEBYTECODE=1 BIND=0.0.0.0 PORT=8080
EXPOSE 8080
CMD ["python", "-m", "apps.kitchen_scale_recognition"]

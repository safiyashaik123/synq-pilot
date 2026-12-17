"""The container configuration. This sandbox (and your Windows machine, until Docker Desktop is
installed) cannot always BUILD the image, so these tests check what can be checked without Docker:

  1. the Dockerfile and .dockerignore are written safely (static checks), and
  2. the exact folder layout the image will contain really runs: only app/, scripts/ and
     migrations/ are copied into an empty folder, and the Dockerfile's own CMD is executed.

Passing these does NOT prove that `docker build` succeeds. The first real build is the proof.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent
DOCKERFILE = (ROOT / "Dockerfile").read_text(encoding="utf-8")
DOCKERIGNORE = (ROOT / ".dockerignore").read_text(encoding="utf-8")


def parse_dockerfile(text):
    """[(KEYWORD, arguments)] with comments skipped and backslash line-continuations joined,
    so that a CMD inside a HEALTHCHECK is part of the HEALTHCHECK, not a CMD of its own."""
    result, pending = [], ""
    for raw in text.splitlines():
        line = raw.strip()
        if not pending and (not line or line.startswith("#")):
            continue
        if line.endswith("\\"):
            pending += line[:-1].strip() + " "
            continue
        full = (pending + line).strip()
        pending = ""
        keyword, _, rest = full.partition(" ")
        result.append((keyword.upper(), rest.strip()))
    return result


INSTRUCTIONS = parse_dockerfile(DOCKERFILE)


def instructions(name):
    """The full text of every instruction with this keyword, e.g. 'COPY app ./app'."""
    return ["%s %s" % (keyword, rest) for keyword, rest in INSTRUCTIONS if keyword == name]


def arguments(name):
    return [rest for keyword, rest in INSTRUCTIONS if keyword == name]


def test_base_image_matches_the_python_version_we_test_with():
    assert instructions("FROM") == ["FROM python:3.11-slim"]


def test_runs_as_a_non_root_user():
    assert instructions("USER") == ["USER app"]
    assert DOCKERFILE.index("USER app") > DOCKERFILE.index("COPY migrations")  # root only until files are copied


def test_installs_runtime_requirements_only():
    assert "COPY requirements.txt ./" in instructions("COPY")
    assert arguments("RUN") == ["useradd --create-home --uid 10001 app", "pip install -r requirements.txt"]
    assert not any("requirements-dev" in text for text in instructions("COPY") + instructions("RUN"))


def test_copies_only_the_three_runtime_folders_never_the_whole_project():
    copies = instructions("COPY")
    assert not instructions("ADD")
    assert not any(arg.split()[0] in (".", "./", "*") for arg in arguments("COPY"))
    assert set(copies) == {"COPY requirements.txt ./", "COPY app ./app", "COPY scripts ./scripts",
                           "COPY migrations ./migrations"}
    for folder in ("app", "scripts", "migrations"):
        assert (ROOT / folder).is_dir()


def test_no_secret_or_connection_string_appears_in_the_dockerfile():
    declared = " ".join(arguments("ENV") + arguments("ARG")).upper()
    assert not any(word in declared for word in ("DATABASE", "PASSWORD", "SECRET", "TOKEN", "KEY"))
    assert "postgresql://" not in DOCKERFILE and ".env" not in " ".join(instructions("COPY"))


def test_start_command_binds_all_interfaces_uses_port_and_replaces_the_shell():
    (cmd,) = arguments("CMD")
    argv = json.loads(cmd)
    assert argv[:2] == ["sh", "-c"] and argv[2].startswith("exec uvicorn app.main:app")
    assert "--host 0.0.0.0" in argv[2] and "${PORT:-8000}" in argv[2]
    assert "--reload" not in argv[2] and "--workers" not in argv[2]


def test_healthcheck_uses_the_database_free_endpoint():
    (hc,) = arguments("HEALTHCHECK")
    assert hc.startswith("--interval") and "CMD [" in hc
    assert "/health'" in hc and "/ready" not in hc


@pytest.mark.parametrize("pattern", [".env", ".env.*", ".demo-credentials*", "*credentials*.json", ".git",
                                     ".venv", "tests", "__pycache__"])
def test_dockerignore_excludes(pattern):
    assert pattern in [line.strip() for line in DOCKERIGNORE.splitlines()]


def test_dockerignore_never_excludes_what_the_image_needs():
    ignored = {line.strip() for line in DOCKERIGNORE.splitlines() if line.strip() and not line.startswith("#")}
    assert not ignored & {"app", "scripts", "migrations", "requirements.txt"}


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]

def test_the_image_layout_runs_with_the_dockerfiles_own_command(db_url, tmp_path):
    """Copy ONLY what the Dockerfile copies into an empty folder (no tests, no .env, no
    credentials file; the layout is built from the Dockerfile's own COPY lines), then run
    the Dockerfile's CMD with PORT set and the database URL passed as an environment
    variable, exactly as the platform will."""

    image = tmp_path / "app-image"
    image.mkdir()

    for arguments_of_copy in arguments("COPY"):
        source, destination = arguments_of_copy.split()
        target = image / destination

        if (ROOT / source).is_dir():
            shutil.copytree(
                ROOT / source,
                target,
                ignore=shutil.ignore_patterns("__pycache__")
            )
        else:
            shutil.copy(ROOT / source, target)

    assert not any(
        p.name.startswith((".env", ".demo-credentials"))
        for p in image.rglob("*")
    )

    (cmd,) = arguments("CMD")
    argv = json.loads(cmd)
    port = _free_port()

    # Docker uses sh -c, which is unavailable on Windows.
    # Use the current Python environment to launch the app on Windows.
    if os.name == "nt":
        argv = [
            sys.executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "0.0.0.0",
            "--port",
            str(port)
        ]

    bin_dir = str(Path(sys.executable).parent)

    env = {
        "PATH": bin_dir + os.pathsep + os.environ["PATH"],
        "PORT": str(port),
        "DATABASE_URL": db_url,
        "PYTHONUNBUFFERED": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "SYSTEMROOT": os.environ.get("SYSTEMROOT", r"C:\Windows"),
        "WINDIR": os.environ.get("WINDIR", r"C:\Windows"),
        "TEMP": os.environ.get("TEMP", ""),
        "TMP": os.environ.get("TMP", "")
    }

    proc = subprocess.Popen(
        argv,
        cwd=image,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True
    )

    base = "http://127.0.0.1:%d" % port

    try:
        # Give the application a short window to start.
        for _ in range(50):
            try:
                response = httpx.get(base + "/health", timeout=0.2)
                if response.status_code == 200:
                    break
            except httpx.TransportError:
                time.sleep(0.2)
        else:
            if proc.poll() is None:
                proc.terminate()

            output, _ = proc.communicate(timeout=5)

            pytest.fail(
                "The server from the image layout did not come up.\n"
                "Server output:\n" + output
            )

        assert httpx.get(base + "/health", timeout=5).json() == {
            "status": "ok"
        }

        assert httpx.get(base + "/ready", timeout=5).json() == {
            "status": "ready"
        }

        assert httpx.post(
            base + "/events",
            json={},
            timeout=5
        ).status_code == 401

    finally:
        if proc.poll() is None:
            proc.terminate()

        output, _ = proc.communicate(timeout=5)

    assert db_url not in output
    assert "postgresql://" not in output
#!/usr/bin/env python3
"""Start the ProteusFlow tool server for a local AI agent.

Uses the repo's .venv when it exists, then serves MCP on stdin/stdout.
Cursor launches this via .cursor/mcp.json. Do not print to stdout.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"


def _venv_python() -> Path:
    if os.name == "nt":
        return ROOT / ".venv" / "Scripts" / "python.exe"
    return ROOT / ".venv" / "bin" / "python"


def main() -> None:
    venv_python = _venv_python()
    venv_root = ROOT / ".venv"
    if not venv_python.is_file():
        sys.stderr.write(
            "ProteusFlow has no virtualenv yet. From the repository root, run:\n"
            "  python3 -m venv .venv\n"
            "  .venv/bin/pip install -r backend/requirements.txt\n"
            "ffmpeg must also be on PATH. On Windows use .venv\\Scripts\\pip.exe.\n"
        )
        raise SystemExit(1)
    # The venv interpreter is a symlink to the system Python, so comparing
    # resolved executables never switches into the environment that has deps.
    if Path(sys.prefix).resolve() != venv_root.resolve():
        os.execv(str(venv_python), [str(venv_python), str(Path(__file__).resolve()), *sys.argv[1:]])

    os.chdir(BACKEND)
    sys.path.insert(0, str(BACKEND))
    from app.mcp_server import serve

    serve()


if __name__ == "__main__":
    main()

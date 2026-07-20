#!/usr/bin/python3
import subprocess
import venv
from pathlib import Path

_DIR = Path(__file__).parent
_VENV_DIR = _DIR / "venv"


# Create virtual environment
builder = venv.EnvBuilder(with_pip=True)
context = builder.ensure_directories(str(_VENV_DIR))
builder.create(str(_VENV_DIR))

# Upgrade dependencies
pip = [context.env_exe, "-m", "pip"]
subprocess.check_call(pip + ["install", "--upgrade", "pip"])
subprocess.check_call(pip + ["install", "--upgrade", "setuptools", "wheel"])

# Install requirements
subprocess.check_call(
    pip
    + [
        "install",
        "-r",
        str(_DIR / "requirements.txt"),
    ]
)

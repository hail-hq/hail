"""A test run never sends telemetry, even from a checkout whose .env turns it on."""

import os
import subprocess
import sys
import textwrap
from pathlib import Path


def test_a_test_run_turns_telemetry_off_over_an_env_file(tmp_path: Path) -> None:
    """The pytest11 plugin wins over a deployment .env in the working directory."""
    (tmp_path / ".env").write_text(
        "HAIL_LOGFIRE_ENABLED=true\n"
        "LOGFIRE_TOKEN=test-only-placeholder\n"
        "LOGFIRE_ENVIRONMENT=production\n"
    )
    (tmp_path / "test_inner.py").write_text(textwrap.dedent("""
            from hailhq.core import telemetry
            from hailhq.core.config import settings


            def test_off():
                assert settings.hail_logfire_enabled is False
                assert telemetry.configure_telemetry("hail-voicebot") is False
            """))
    env = {**os.environ, "HAIL_LOGFIRE_ENABLED": "true"}
    env.pop("PYTEST_ADDOPTS", None)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "test_inner.py",
        ],
        cwd=tmp_path,
        env=env,
        text=True,
        capture_output=True,
        check=False,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr

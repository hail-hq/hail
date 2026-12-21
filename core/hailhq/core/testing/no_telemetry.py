"""Pytest plugin: a test run never sends telemetry.

The settings read ``.env`` from the working directory, and a checkout's ``.env``
can hold a deployment's Logfire settings (token, environment, switch on). A test
run from there, of the voicebot for example, would then send its fake calls to
that Logfire project. hailhq-core registers this module as a ``pytest11`` entry
point, so pytest imports it before any conftest or test module, before the
settings are first read. Environment variables win over ``.env``.

A test of the telemetry code turns it on itself: in the environment of its own
subprocess, or by patching ``settings``, with an in-memory exporter.
"""

import os

os.environ["HAIL_LOGFIRE_ENABLED"] = "false"
# The logfire library's own switch, for any code that calls logfire.configure().
os.environ["LOGFIRE_SEND_TO_LOGFIRE"] = "false"

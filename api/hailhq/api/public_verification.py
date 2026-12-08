from pathlib import Path

from fastapi import FastAPI
from starlette.datastructures import URL
from starlette.routing import Match, Route
from starlette.staticfiles import StaticFiles
from starlette.types import Scope


class _CloudVerificationRoute(Route):
    def matches(self, scope: Scope) -> tuple[Match, Scope]:
        match, child_scope = super().matches(scope)
        if match is not Match.NONE and URL(scope=scope).hostname != "api.hail.so":
            return Match.NONE, {}
        return match, child_scope


def register_verification_files(
    app: FastAPI, *, public_dir: Path = Path(__file__).parent / "public"
) -> None:
    static_files = StaticFiles(directory=public_dir, check_dir=False)
    for path in sorted((public_dir / ".well-known").glob("*")):
        if path.is_file():
            app.routes.append(
                _CloudVerificationRoute(
                    f"/.well-known/{path.name}",
                    static_files,
                    methods=["GET"],
                    include_in_schema=False,
                )
            )

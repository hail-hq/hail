from pathlib import Path

from fastapi import FastAPI
from hailhq.core.config import settings
from hailhq.core.urls import url_variants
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
    if settings.hail_api_key or settings.hail_auth_url not in url_variants(
        "https://hail.so/api/auth"
    ):
        return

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

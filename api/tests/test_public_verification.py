import httpx
from hailhq.api.main import app
from hailhq.api.public_verification import register_verification_files
from hailhq.core.config import settings


async def test_verification_files_are_public_only_on_the_cloud_api(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "hail_auth_url", "https://hail.so/api/auth")
    monkeypatch.setattr(settings, "hail_api_key", "")
    path = "/.well-known/example-verification.txt"
    file = tmp_path / path.lstrip("/")
    file.parent.mkdir()
    file.write_bytes(b"example-verification")

    monkeypatch.setattr(app.router, "routes", app.router.routes.copy())
    monkeypatch.setattr(app, "openapi_schema", None)
    register_verification_files(app, public_dir=tmp_path)

    transport = httpx.ASGITransport(app=app, client=("198.51.100.47", 123))
    async with httpx.AsyncClient(
        transport=transport, base_url="https://api.hail.so"
    ) as client:
        response = await client.get(path)
        head = await client.head(path)
        post = await client.post(path)
        missing = await client.post("/.well-known/unknown.txt")
        self_host = await client.get("https://api.self-host.test" + path)
        self_host_post = await client.post("https://api.self-host.test" + path)

    assert response.status_code == 200
    assert response.headers["content-type"] == "text/plain; charset=utf-8"
    assert response.content == b"example-verification"
    assert head.status_code == 200
    assert head.content == b""
    assert post.status_code == 405
    assert set(post.headers["allow"].split(", ")) == {"GET", "HEAD"}
    assert missing.status_code == 404
    assert self_host.status_code == 404
    assert self_host_post.status_code == 404
    assert path not in app.openapi()["paths"]


async def test_self_host_does_not_register_cloud_verification_files(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "hail_auth_url", "")
    monkeypatch.setattr(settings, "hail_api_key", "hl_live_test")
    path = "/.well-known/example-verification.txt"
    file = tmp_path / path.lstrip("/")
    file.parent.mkdir()
    file.write_bytes(b"example-verification")

    monkeypatch.setattr(app.router, "routes", app.router.routes.copy())
    register_verification_files(app, public_dir=tmp_path)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url="https://api.hail.so"
    ) as client:
        assert (await client.get(path)).status_code == 404

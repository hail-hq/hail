"""Hail's Google Cloud locations: each path runs where it answers fastest."""

import pytest
from hailhq.core import google_cloud
from hailhq.core.config import settings


@pytest.fixture(autouse=True)
def _project(monkeypatch):
    monkeypatch.setattr(settings, "google_cloud_project", "hail-project")
    monkeypatch.setattr(settings, "google_cloud_location", "")
    monkeypatch.setattr(settings, "google_cloud_chat_location", "")
    monkeypatch.setattr(settings, "google_cloud_embedding_location", "")


def test_every_path_defaults_to_global():
    assert google_cloud.location() == "global"
    assert google_cloud.chat_location() == "global"
    assert google_cloud.embedding_location() == "global"


def test_chat_and_embeddings_follow_the_speech_location_when_unset(monkeypatch):
    monkeypatch.setattr(settings, "google_cloud_location", "eu")
    assert google_cloud.chat_location() == "eu"
    assert google_cloud.embedding_location() == "eu"


def test_each_path_takes_its_own_location(monkeypatch):
    monkeypatch.setattr(settings, "google_cloud_chat_location", "eu")
    monkeypatch.setattr(settings, "google_cloud_embedding_location", "europe-west3")
    assert google_cloud.location() == "global"
    assert google_cloud.chat_location() == "eu"
    assert google_cloud.embedding_location() == "europe-west3"


@pytest.mark.parametrize(
    ("where", "host"),
    [
        ("global", "aiplatform.googleapis.com"),
        ("eu", "aiplatform.eu.rep.googleapis.com"),
        ("us", "aiplatform.us.rep.googleapis.com"),
        ("europe-west3", "europe-west3-aiplatform.googleapis.com"),
    ],
)
def test_each_location_has_its_own_host(where, host):
    assert google_cloud.vertex_model_url("m", "predict", where) == (
        f"https://{host}/v1/projects/hail-project/locations/{where}"
        "/publishers/google/models/m:predict"
    )


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        # Google serves speech and chat on global, eu and us only.
        ("google_cloud_location", "europe-west3"),
        ("google_cloud_chat_location", "europe-west3"),
        ("google_cloud_embedding_location", "europe/west3"),
        ("google_cloud_embedding_location", "example.com"),
    ],
)
def test_a_location_google_cannot_serve_is_refused(monkeypatch, setting, value):
    monkeypatch.setattr(settings, setting, value)
    with pytest.raises(ValueError, match="must be global, eu, us"):
        {
            "google_cloud_location": google_cloud.location,
            "google_cloud_chat_location": google_cloud.chat_location,
            "google_cloud_embedding_location": google_cloud.embedding_location,
        }[setting]()


def test_warm_loads_a_token_ahead_of_the_first_request(monkeypatch):
    refreshed = []

    class Credentials:
        def refresh(self, request):
            refreshed.append(request)

    monkeypatch.setattr(google_cloud, "_credentials", Credentials)
    google_cloud.warm()
    assert len(refreshed) == 1


def test_warm_fails_open(monkeypatch, caplog):
    def missing():
        raise google_cloud.GoogleAuthError("no key file")

    monkeypatch.setattr(google_cloud, "_credentials", missing)
    google_cloud.warm()
    assert "could not load ahead of a call" in caplog.text


def test_warm_does_nothing_without_a_project(monkeypatch):
    monkeypatch.setattr(settings, "google_cloud_project", "")

    def never():
        raise AssertionError("no project: nothing to load")

    monkeypatch.setattr(google_cloud, "_credentials", never)
    google_cloud.warm()

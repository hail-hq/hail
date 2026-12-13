from __future__ import annotations

from hailhq.core import system_email
from hailhq.core.config import settings


def test_forward_stopped_links_to_email_settings(monkeypatch):
    monkeypatch.setattr(settings, "hail_base_url", "https://app.example.com")
    _, text, html = system_email.render_forward_stopped(address="sam.lee@example.com")
    assert "https://app.example.com/console/email/settings" in text
    assert 'href="https://app.example.com/console/email/settings"' in html


def test_forward_stopped_has_no_link_without_a_base_url(monkeypatch):
    monkeypatch.setattr(settings, "hail_base_url", "")
    _, text, html = system_email.render_forward_stopped(address="sam.lee@example.com")
    assert "Manage forwarding" not in text
    assert "<a " not in html

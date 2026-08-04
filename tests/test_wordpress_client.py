from unittest.mock import MagicMock, patch

import httpx

from app.services.wordpress_client import WordPressClient, WordPressCheckResult


def test_base_url_preserves_www_host():
    client = WordPressClient()
    assert client._base_url("https://www.hetgroeneerf.nl/") == "https://www.hetgroeneerf.nl/"


def test_base_url_adds_scheme_without_stripping_www():
    client = WordPressClient()
    assert client._base_url("www.example.nl") == "https://www.example.nl/"


def test_find_plugin_by_display_name():
    client = WordPressClient(plugin_name="Google Analytics Insertion")
    match = client._find_plugin([
        {"plugin": "akismet/akismet", "name": "Akismet", "status": "active"},
        {"plugin": "gai/gai", "name": "Google Analytics Insertion", "status": "active"},
    ])
    assert match["plugin"] == "gai/gai"


class _FakeResponse:
    def __init__(self, status_code, json_data=None, headers=None):
        self.status_code = status_code
        self._json_data = json_data
        self.headers = headers or {}

    def json(self):
        return self._json_data


def test_remediate_login_invalid_on_401():
    client = WordPressClient()
    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.__exit__.return_value = False
    fake_client.get.return_value = _FakeResponse(401, headers={"www-authenticate": "Basic"})

    with patch("app.services.wordpress_client.httpx.Client", return_value=fake_client):
        result = client.remediate("https://www.example.nl/", "user", "pass", dry_run=True)

    assert isinstance(result, WordPressCheckResult)
    assert result.status == "login_invalid"
    assert result.http_status == 401


def test_remediate_login_blocked_on_waf_403():
    client = WordPressClient()
    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.__exit__.return_value = False
    fake_client.get.return_value = _FakeResponse(403, headers={"content-type": "text/html"})

    with patch("app.services.wordpress_client.httpx.Client", return_value=fake_client):
        result = client.remediate("https://www.example.nl/", "user", "pass", dry_run=True)

    assert result.status == "login_blocked"
    assert result.http_status == 403


def test_remediate_dry_run_finds_plugin_via_rest():
    client = WordPressClient(plugin_name="Google Analytics Insertion")
    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.__exit__.return_value = False

    def get_side_effect(url, params=None):
        if url.endswith("/wp-json/wp/v2/users/me"):
            return _FakeResponse(200, {"id": 1, "name": "Admin"})
        if "/wp-json/wp/v2/themes" in url:
            return _FakeResponse(200, [{"name": "Twenty Twenty-Four", "status": "active"}])
        if url.endswith("/wp-json/wp/v2/plugins"):
            return _FakeResponse(200, [
                {
                    "plugin": "google-analytics-insertion/google-analytics-insertion",
                    "name": "Google Analytics Insertion",
                    "status": "active",
                }
            ])
        return _FakeResponse(404)

    fake_client.get.side_effect = get_side_effect

    events = []
    with patch("app.services.wordpress_client.httpx.Client", return_value=fake_client):
        result = client.remediate(
            "https://www.example.nl/",
            "Jennifer",
            "secret",
            dry_run=True,
            on_progress=events.append,
        )

    assert result.status == "plugin_present_dry_run"
    assert result.plugin_present is True
    assert result.plugin_was_active is True
    assert result.theme_name == "Twenty Twenty-Four"
    assert any("Basic Auth" in e.get("message", "") for e in events)
    assert not any("wp-login.php" in e.get("message", "") for e in events)
    assert not any("wp-admin" in e.get("message", "") for e in events)


def test_remediate_live_removes_plugin_via_rest():
    client = WordPressClient(plugin_name="Google Analytics Insertion")
    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.__exit__.return_value = False

    plugin_list_calls = {"n": 0}

    def get_side_effect(url, params=None):
        if url.endswith("/wp-json/wp/v2/users/me"):
            return _FakeResponse(200, {"id": 1})
        if "/wp-json/wp/v2/themes" in url:
            return _FakeResponse(200, [])
        if url.endswith("/wp-json/wp/v2/plugins"):
            plugin_list_calls["n"] += 1
            if plugin_list_calls["n"] == 1:
                return _FakeResponse(200, [
                    {
                        "plugin": "gai/gai",
                        "name": "Google Analytics Insertion",
                        "status": "active",
                    }
                ])
            return _FakeResponse(200, [])  # after delete
        return _FakeResponse(404)

    fake_client.get.side_effect = get_side_effect
    fake_client.post.return_value = _FakeResponse(200, {"status": "inactive"})
    fake_client.delete.return_value = _FakeResponse(200, {})

    with patch("app.services.wordpress_client.httpx.Client", return_value=fake_client):
        result = client.remediate("example.nl", "user", "pass", dry_run=False)

    assert result.status == "plugin_removed"
    assert result.plugin_removed is True
    fake_client.post.assert_called_once()
    fake_client.delete.assert_called_once()


def test_remediate_plugin_not_found():
    client = WordPressClient(plugin_name="Google Analytics Insertion")
    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.__exit__.return_value = False

    def get_side_effect(url, params=None):
        if url.endswith("/wp-json/wp/v2/users/me"):
            return _FakeResponse(200, {"id": 1})
        if "/wp-json/wp/v2/themes" in url:
            return _FakeResponse(200, [])
        if url.endswith("/wp-json/wp/v2/plugins"):
            return _FakeResponse(200, [{"plugin": "akismet/akismet", "name": "Akismet", "status": "active"}])
        return _FakeResponse(404)

    fake_client.get.side_effect = get_side_effect

    with patch("app.services.wordpress_client.httpx.Client", return_value=fake_client):
        result = client.remediate("example.nl", "user", "pass", dry_run=True)

    assert result.status == "plugin_not_found"


def test_remediate_timeout_is_site_unreachable():
    client = WordPressClient()
    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.__exit__.return_value = False
    fake_client.get.side_effect = httpx.TimeoutException("timeout")

    with patch("app.services.wordpress_client.httpx.Client", return_value=fake_client):
        result = client.remediate("example.nl", "user", "pass", dry_run=True)

    assert result.status == "site_unreachable"


def test_jg_site_only_checks_rest_login_ok():
    client = WordPressClient(plugin_name="Google Analytics Insertion")
    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.__exit__.return_value = False
    fake_client.get.return_value = _FakeResponse(200, {"id": 1, "name": "Admin"})

    events = []
    with patch("app.services.wordpress_client.httpx.Client", return_value=fake_client):
        result = client.remediate(
            "https://jg-example.nl/",
            "hugo",
            "secret",
            dry_run=False,
            jg_site=True,
            on_progress=events.append,
        )

    assert result.status == "jg_login_ok"
    assert "JG" in result.message
    fake_client.post.assert_not_called()
    fake_client.delete.assert_not_called()
    assert any("JG Webmarketing" in e.get("message", "") for e in events)


def test_jg_site_reports_login_invalid_via_rest():
    client = WordPressClient()
    fake_client = MagicMock()
    fake_client.__enter__.return_value = fake_client
    fake_client.__exit__.return_value = False
    fake_client.get.return_value = _FakeResponse(401, headers={"www-authenticate": "Basic"})

    with patch("app.services.wordpress_client.httpx.Client", return_value=fake_client):
        result = client.remediate("jg-example.nl", "hugo", "bad", jg_site=True)

    assert result.status == "login_invalid"
    assert result.message.startswith("[JG]")
    fake_client.post.assert_not_called()

"""Tests for API v1 JWT authentication and social login flows."""

from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import jwt
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache.backends.redis import RedisCache
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from social_django.models import UserSocialAuth

from accounts.services.jwt_tokens import create_access_token, create_refresh_token
from accounts.services.social_exchange import SocialExchangeUnavailableError
from common.frontend_sites import FRONTEND_SITE_SESSION_KEY


class _RedisClientWithoutEval:
    """Redis client missing the atomic consume primitive."""

    def set(self, key, value, ex=None):
        """Accept writes to mimic partial backend support."""
        del key, value, ex
        return True

    def delete(self, key):
        """Accept deletes to mimic partial backend support."""
        del key
        return 0


class _RedisInnerCacheWithoutEval:
    """Inner cache exposing a degraded Redis client."""

    def get_client(self, key, *, write=False):
        """Return a client that cannot perform atomic consume."""
        del key, write
        return _RedisClientWithoutEval()


class _RedisCacheBackendWithoutEval(RedisCache):
    """Redis cache backend lacking the eval capability used by exchange consume."""

    def __init__(self):
        """Initialize the Redis-shaped cache backend for tests."""
        super().__init__("redis://cache.test/1", {})
        self._cache = _RedisInnerCacheWithoutEval()

    def make_and_validate_key(self, key):
        """Return a deterministic Redis key for tests."""
        return f"test-prefix:{key}"


class ApiV1AuthTests(TestCase):
    """Validate the v1 Django Ninja JWT auth endpoints."""

    verify_url = "/api/v1/auth/verify"
    refresh_url = "/api/v1/auth/refresh"
    logout_url = "/api/v1/auth/logout"

    def setUp(self):
        """Create a reusable user fixture."""
        self.User = get_user_model()
        self.user = self.User.objects.create_user(
            username="api_user",
            email="api_user@example.com",
        )
        self.user.set_unusable_password()
        self.user.save(update_fields=["password"])

    def test_verify_returns_current_user_for_valid_token(self):
        """Valid access tokens should resolve the current user."""
        token = create_access_token(self.user)

        response = self.client.get(
            self.verify_url,
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "authenticated": True,
                "user": {
                    "id": self.user.pk,
                    "username": self.user.username,
                    "email": self.user.email,
                    "is_active": True,
                },
            },
        )

    def test_verify_requires_bearer_token(self):
        """Missing bearer tokens should be rejected."""
        response = self.client.get(self.verify_url)

        self.assertEqual(response.status_code, 401)
        self.assertEqual(
            response.json(),
            {
                "code": "invalid_token",
                "message": "The token is invalid or has expired.",
            },
        )

    def test_verify_rejects_wrong_authorization_scheme(self):
        """Unexpected authorization schemes should be rejected."""
        response = self.client.get(
            self.verify_url,
            HTTP_AUTHORIZATION="Token abc123",
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "invalid_token")

    def test_verify_rejects_forged_token(self):
        """Tokens signed with the wrong secret should be rejected."""
        forged_token = jwt.encode(
            {
                "sub": str(self.user.pk),
                "type": "access",
                "iat": timezone.now(),
                "exp": timezone.now() + timedelta(minutes=5),
            },
            "wrong-secret",
            algorithm=settings.JWT_ALGORITHM,
        )

        response = self.client.get(
            self.verify_url,
            HTTP_AUTHORIZATION=f"Bearer {forged_token}",
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "invalid_token")

    def test_verify_rejects_expired_token(self):
        """Expired tokens should be rejected."""
        expired_token = jwt.encode(
            {
                "sub": str(self.user.pk),
                "type": "access",
                "iat": timezone.now() - timedelta(minutes=10),
                "exp": timezone.now() - timedelta(minutes=5),
            },
            settings.JWT_SECRET_KEY,
            algorithm=settings.JWT_ALGORITHM,
        )

        response = self.client.get(
            self.verify_url,
            HTTP_AUTHORIZATION=f"Bearer {expired_token}",
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "invalid_token")

    def test_verify_rejects_token_for_disabled_user(self):
        """Previously issued tokens should fail once the user is disabled."""
        token = create_access_token(self.user)
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])

        response = self.client.get(
            self.verify_url,
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "invalid_token")

    def test_verify_rejects_token_for_merged_user(self):
        """Previously issued tokens should fail once the user is merged."""
        token = create_access_token(self.user)
        target = self.User.objects.create_user(
            username="verify_merge_target",
            email="verify_merge_target@example.com",
        )
        self.user.merged_into = target
        self.user.is_active = False
        self.user.save(update_fields=["merged_into", "is_active"])

        response = self.client.get(
            self.verify_url,
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "invalid_token")

    def test_verify_rejects_token_for_deleted_user(self):
        """Previously issued tokens should fail once the user is deleted."""
        token = create_access_token(self.user)
        self.user.delete()

        response = self.client.get(
            self.verify_url,
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "invalid_token")

    def test_refresh_rotates_refresh_token(self):
        """Refreshing should return a new token pair."""
        refresh_token = create_refresh_token(self.user)

        response = self.client.post(
            self.refresh_url,
            {"refresh_token": refresh_token},
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertNotEqual(payload["refresh_token"], refresh_token)
        self.assertEqual(payload["user"]["id"], self.user.id)
        self.assertEqual(payload["token_type"], "Bearer")
        self.assertEqual(payload["expires_in"], settings.JWT_ACCESS_TTL_SECONDS)
        self.assertTrue(payload["access_token"])

    def test_refresh_rejects_token_after_successful_rotation(self):
        """A refresh token should become unusable after a successful rotation."""
        refresh_token = create_refresh_token(self.user)

        first_response = self.client.post(
            self.refresh_url,
            {"refresh_token": refresh_token},
            content_type="application/json",
        )
        second_response = self.client.post(
            self.refresh_url,
            {"refresh_token": refresh_token},
            content_type="application/json",
        )

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 401)
        self.assertEqual(second_response.json()["code"], "invalid_token")

    def test_refresh_rejects_invalid_token(self):
        """An unparseable refresh token should be rejected."""
        response = self.client.post(
            self.refresh_url,
            {"refresh_token": "not-a-token"},
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "invalid_token")

    def test_logout_revokes_refresh_token(self):
        """Logging out should revoke the provided refresh token."""
        refresh_token = create_refresh_token(self.user)

        response = self.client.post(
            self.logout_url,
            {"refresh_token": refresh_token},
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"revoked": True})

        second_response = self.client.post(
            self.refresh_url,
            {"refresh_token": refresh_token},
            content_type="application/json",
        )
        self.assertEqual(second_response.status_code, 401)

    def test_logout_rejects_invalid_token(self):
        """Logging out with an invalid token should be rejected."""
        response = self.client.post(
            self.logout_url,
            {"refresh_token": "invalid"},
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["code"], "invalid_token")

    def test_me_endpoint_returns_authenticated_user(self):
        """The /me endpoint should return the authenticated user payload."""
        token = create_access_token(self.user)

        response = self.client.get(
            "/api/v1/auth/me",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id"], self.user.pk)
        self.assertEqual(response.json()["username"], self.user.username)

    @patch("accounts.api_v1.consume_exchange_code")
    def test_social_exchange_code_can_only_be_used_once(self, consume_mock):
        """The exchange endpoint should reject a reused one-time code."""
        consume_mock.side_effect = [
            {"user_id": self.user.pk, "provider": "github"},
            None,
        ]

        first_response = self.client.post(
            "/api/v1/auth/social/exchange",
            {"exchange_code": "one-time-code"},
            content_type="application/json",
        )
        second_response = self.client.post(
            "/api/v1/auth/social/exchange",
            {"exchange_code": "one-time-code"},
            content_type="application/json",
        )

        self.assertEqual(first_response.status_code, 200)
        self.assertTrue(first_response.json()["access_token"])
        self.assertEqual(second_response.status_code, 401)
        self.assertEqual(second_response.json()["code"], "invalid_exchange_code")

    @patch(
        "accounts.services.social_exchange_store._default_cache",
        return_value=_RedisCacheBackendWithoutEval(),
    )
    def test_social_exchange_returns_503_when_exchange_storage_unavailable(
        self,
        _cache_mock,
    ):
        """The exchange endpoint should fail closed when Redis support is missing."""
        response = self.client.post(
            "/api/v1/auth/social/exchange",
            {"exchange_code": "one-time-code"},
            content_type="application/json",
        )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["code"], "social_exchange_unavailable")

    @override_settings(
        FRONTEND_CN_APP_URL="https://open-share.cn",
        FRONTEND_GLOBAL_APP_URL="https://open-share.com",
        SOCIAL_AUTH_ATOMGIT_KEY="key",
        SOCIAL_AUTH_ATOMGIT_SECRET="secret",
    )
    def test_atomgit_login_can_only_start_from_cn_frontend(self):
        """The global frontend must not be able to start an AtomGit login."""
        global_response = self.client.post(
            "/api/v1/auth/social/atomgit/start?frontend_site=cn",
            HTTP_ORIGIN="https://open-share.com",
        )
        cn_response = self.client.post(
            "/api/v1/auth/social/atomgit/start?frontend_site=cn",
            HTTP_ORIGIN="https://open-share.cn",
        )

        self.assertEqual(global_response.status_code, 404)
        self.assertEqual(global_response.json()["code"], "provider_not_available")
        self.assertEqual(cn_response.status_code, 303)

    @override_settings(
        FRONTEND_CN_APP_URL="https://open-share.cn",
        FRONTEND_GLOBAL_APP_URL="https://open-share.com",
        SOCIAL_AUTH_GITHUB_KEY="github-key",
        SOCIAL_AUTH_GITHUB_SECRET="secret",
        SOCIAL_AUTH_ATOMGIT_KEY="atomgit-key",
        SOCIAL_AUTH_ATOMGIT_SECRET="secret",
    )
    def test_social_login_post_redirects_to_provider_authorization(self):
        """A trusted frontend form starts OAuth without a backend page or CSRF cookie."""
        providers = (
            (
                "github",
                "global",
                "https://open-share.com",
                "github.com",
                "/login/oauth/authorize",
            ),
            (
                "atomgit",
                "cn",
                "https://open-share.cn",
                "atomgit.com",
                "/oauth/authorize",
            ),
        )
        for provider, site, frontend_url, host, authorize_path in providers:
            with self.subTest(provider=provider):
                client = Client(enforce_csrf_checks=True)
                start_path = (
                    f"/api/v1/auth/social/{provider}/start?frontend_site={site}"
                )
                callback = f"/api/v1/auth/social/{provider}/callback"
                self.assertEqual(
                    client.get(start_path, HTTP_ORIGIN=frontend_url).status_code, 405
                )

                response = client.post(
                    f"{start_path}&next=https://other.example",
                    {"next": "https://other.example"},
                    HTTP_ORIGIN=frontend_url,
                )

                self.assertEqual(response.status_code, 303)
                authorization = urlparse(response.url)
                self.assertEqual(
                    (authorization.scheme, authorization.netloc, authorization.path),
                    ("https", host, authorize_path),
                )
                self.assertTrue(parse_qs(authorization.query)["state"][0])
                self.assertEqual(client.session[FRONTEND_SITE_SESSION_KEY], site)
                self.assertEqual(client.session["next"], callback)

    @override_settings(
        SOCIAL_AUTH_GITHUB_KEY="github-key", SOCIAL_AUTH_GITHUB_SECRET="secret"
    )
    def test_admin_login_form_preserves_requested_page(self):
        """The admin uses the same POST handoff and returns to the requested admin page."""
        client = Client(enforce_csrf_checks=True)
        expected_next = reverse("admin:accounts_user_changelist")
        form = client.get(reverse("admin:login"), {"next": expected_next})
        begin_path = reverse("social:begin", args=["github"])
        self.assertContains(form, f'<form method="post" action="{begin_path}">')
        self.assertContains(
            form, f'<input type="hidden" name="next" value="{expected_next}">'
        )
        self.assertEqual(
            client.post(begin_path, {"next": expected_next}).status_code, 403
        )

        response = client.post(
            begin_path,
            {
                "next": expected_next,
                "csrfmiddlewaretoken": str(form.context["csrf_token"]),
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(urlparse(response.url).netloc, "github.com")
        self.assertEqual(client.session["next"], expected_next)

    @override_settings(
        FRONTEND_CN_APP_URL="https://open-share.cn",
        FRONTEND_GLOBAL_APP_URL="https://open-share.com",
        SOCIAL_AUTH_GITHUB_KEY="key",
        SOCIAL_AUTH_GITHUB_SECRET="secret",
    )
    def test_social_login_requires_an_exact_trusted_browser_origin(self):
        """Neither the site marker nor the Referer can authorize this POST."""
        for origin in (
            None,
            "null",
            "https://other.example",
            "https://open-share.cn:1234",
            "http://[",
        ):
            with self.subTest(origin=origin):
                headers = {"Referer": "https://open-share.cn/login"}
                if origin is not None:
                    headers["Origin"] = origin
                response = self.client.post(
                    "/api/v1/auth/social/github/start?frontend_site=cn",
                    {"access_token": create_access_token(self.user)},
                    headers=headers,
                )

                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json()["code"], "frontend_site_not_allowed")
                self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)

    @override_settings(
        CORS_ALLOWED_ORIGINS=["http://127.0.0.1:5173"],
        FRONTEND_CN_APP_URL="http://localhost:5173",
        FRONTEND_GLOBAL_APP_URL="https://open-share.com",
        SOCIAL_AUTH_GITHUB_KEY="key",
        SOCIAL_AUTH_GITHUB_SECRET="secret",
    )
    def test_local_login_uses_the_frontend_build_marker(self):
        """Local development may start authorization for either frontend build."""
        response = self.client.post(
            "/api/v1/auth/social/github/start?frontend_site=global",
            HTTP_ORIGIN="http://127.0.0.1:5173",
        )

        self.assertEqual(response.status_code, 303)
        self.assertEqual(self.client.session[FRONTEND_SITE_SESSION_KEY], "global")

    @override_settings(
        FRONTEND_CN_APP_URL="https://open-share.cn",
        FRONTEND_GLOBAL_APP_URL="https://open-share.com",
        SOCIAL_AUTH_GITHUB_KEY="key",
        SOCIAL_AUTH_GITHUB_SECRET="secret",
    )
    @patch("accounts.api_v1.create_exchange_code", return_value="global-code")
    def test_social_callback_returns_to_the_frontend_saved_in_session(self, _mock):
        """OAuth callbacks should return to the frontend that started the flow."""
        self.client.force_login(self.user)
        session = self.client.session
        session[FRONTEND_SITE_SESSION_KEY] = "global"
        session.save()
        UserSocialAuth.objects.create(user=self.user, provider="github", uid="github")

        response = self.client.get("/api/v1/auth/social/github/callback")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(urlparse(response.url).netloc, "open-share.com")
        self.assertEqual(
            parse_qs(urlparse(response.url).query)["exchange_code"], ["global-code"]
        )

    @override_settings(
        FRONTEND_APP_URL="https://frontend.example",
        FRONTEND_SOCIAL_CALLBACK_PATH="/auth/social/callback",
    )
    @patch("accounts.api_v1._get_provider_or_error", return_value={})
    @patch(
        "accounts.api_v1.create_exchange_code",
        side_effect=SocialExchangeUnavailableError("redis required"),
    )
    def test_social_callback_redirects_with_authentication_failed_when_exchange_creation_fails(
        self,
        _create_exchange_code_mock,
        _provider_mock,
    ):
        """The SPA handoff should fail safely when an exchange code cannot be created."""
        self.client.force_login(self.user)
        UserSocialAuth.objects.create(user=self.user, provider="github", uid="github-1")

        response = self.client.get("/api/v1/auth/social/github/callback")

        self.assertEqual(response.status_code, 302)
        query = parse_qs(urlparse(response.url).query)
        self.assertEqual(query["provider"], ["github"])
        self.assertEqual(query["error"], ["authentication_failed"])

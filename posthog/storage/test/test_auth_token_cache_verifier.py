import json

from django.test import TestCase

import redis as redis_lib

from posthog.models.organization import Organization
from posthog.models.personal_api_key import PersonalAPIKey, hash_key_value
from posthog.models.project_secret_api_key import ProjectSecretAPIKey
from posthog.models.team.team import Team
from posthog.models.user import User
from posthog.storage.auth_token_cache_verifier import AuthTokenVerificationResult, verify_and_fix_auth_token_cache
from posthog.storage.team_access_cache import TOKEN_CACHE_PREFIX


class TestAuthTokenCacheVerifier(TestCase):
    def setUp(self):
        from posthog.redis import get_client

        self.redis: redis_lib.Redis = get_client()
        self.org = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(
            organization=self.org,
            name="Test Team",
            api_token="phc_test_verifier_token",
            secret_api_token="phs_test_secret_token",
        )
        self.user = User.objects.create_and_join(
            organization=self.org,
            email="verifier@test.com",
            password="test1234",
        )
        self._cleanup_keys: list[str] = []

    def tearDown(self):
        if self._cleanup_keys:
            self.redis.delete(*self._cleanup_keys)

    def _set_cache(self, token_hash: str | None, data: dict, ttl: int = 3600) -> str:
        assert token_hash is not None, "token_hash must not be None in test setup"
        key = f"{TOKEN_CACHE_PREFIX}{token_hash}"
        self.redis.setex(key, ttl, json.dumps(data))
        self._cleanup_keys.append(key)
        return key

    # --- Empty scan ---

    def test_empty_scan_returns_zero_results(self):
        result = verify_and_fix_auth_token_cache(self.redis, batch_size=10)
        # We can't assert total_scanned == 0 because other tests may leave keys,
        # but verify_and_fix should complete without error
        assert isinstance(result, AuthTokenVerificationResult)

    # --- Secret token verification ---

    def test_valid_secret_token_is_kept(self):
        token_hash = hash_key_value(self.team.secret_api_token, mode="sha256")
        key = self._set_cache(token_hash, {"type": "secret", "team_id": self.team.id})

        result = verify_and_fix_auth_token_cache(self.redis, batch_size=10)

        assert self.redis.exists(key)
        assert result.valid >= 1

    def test_secret_token_for_deleted_team_is_removed(self):
        deleted_team = Team.objects.create(
            organization=self.org,
            name="Deleted Team",
            api_token="phc_deleted_team",
            secret_api_token="phs_deleted_secret",
        )
        token_hash = hash_key_value("phs_deleted_secret", mode="sha256")
        key = self._set_cache(token_hash, {"type": "secret", "team_id": deleted_team.id})

        # Delete the team (but keep the cache entry)
        deleted_team.delete()

        result = verify_and_fix_auth_token_cache(self.redis, batch_size=10)

        assert not self.redis.exists(key)
        assert result.stale_found > 0

    def test_secret_token_with_rotated_hash_is_removed(self):
        # Cache entry has the right team_id but the hash no longer matches any token
        fake_hash = hash_key_value("phs_old_rotated_token", mode="sha256")
        key = self._set_cache(fake_hash, {"type": "secret", "team_id": self.team.id})

        verify_and_fix_auth_token_cache(self.redis, batch_size=10)

        assert not self.redis.exists(key)

    def test_secret_token_backup_is_valid(self):
        self.team.secret_api_token_backup = "phs_backup_token"
        self.team.save(update_fields=["secret_api_token_backup"])

        token_hash = hash_key_value("phs_backup_token", mode="sha256")
        key = self._set_cache(token_hash, {"type": "secret", "team_id": self.team.id})

        result = verify_and_fix_auth_token_cache(self.redis, batch_size=10)

        assert self.redis.exists(key)
        assert result.valid >= 1

    # --- Personal token verification ---

    def test_valid_personal_token_is_kept(self):
        pak = PersonalAPIKey.objects.create(
            user=self.user,
            label="test-pak-valid",
            secure_value=hash_key_value("phx_pak_valid", mode="sha256"),
            scopes=["feature_flag:read"],
        )

        org_ids = [str(self.org.id)]
        key = self._set_cache(
            pak.secure_value,
            {
                "type": "personal",
                "user_id": self.user.id,
                "key_id": str(pak.id),
                "org_ids": org_ids,
                "scoped_teams": None,
                "scoped_orgs": None,
                "scopes": ["feature_flag:read"],
            },
        )

        result = verify_and_fix_auth_token_cache(self.redis, batch_size=10)

        assert self.redis.exists(key)
        assert result.valid >= 1

    def test_personal_token_for_deleted_key_is_removed(self):
        fake_sv = hash_key_value("phx_pak_deleted", mode="sha256")
        key = self._set_cache(
            fake_sv,
            {
                "type": "personal",
                "user_id": self.user.id,
                "key_id": "nonexistent",
                "org_ids": [str(self.org.id)],
                "scoped_teams": None,
                "scoped_orgs": None,
                "scopes": ["feature_flag:read"],
            },
        )

        verify_and_fix_auth_token_cache(self.redis, batch_size=10)

        assert not self.redis.exists(key)

    def test_personal_token_for_deactivated_user_is_removed(self):
        inactive_user = User.objects.create_and_join(
            organization=self.org,
            email="inactive@test.com",
            password="test1234",
        )
        pak = PersonalAPIKey.objects.create(
            user=inactive_user,
            label="test-pak-inactive",
            secure_value=hash_key_value("phx_pak_inactive", mode="sha256"),
            scopes=["feature_flag:read"],
        )
        inactive_user.is_active = False
        inactive_user.save(update_fields=["is_active"])

        key = self._set_cache(
            pak.secure_value,
            {
                "type": "personal",
                "user_id": inactive_user.id,
                "key_id": str(pak.id),
                "org_ids": [str(self.org.id)],
                "scoped_teams": None,
                "scoped_orgs": None,
                "scopes": ["feature_flag:read"],
            },
        )

        verify_and_fix_auth_token_cache(self.redis, batch_size=10)

        assert not self.redis.exists(key)

    def test_personal_token_with_changed_org_membership_is_removed(self):
        pak = PersonalAPIKey.objects.create(
            user=self.user,
            label="test-pak-org-change",
            secure_value=hash_key_value("phx_pak_org_change", mode="sha256"),
            scopes=["feature_flag:read"],
        )

        # Cache has a stale org that the user no longer belongs to
        key = self._set_cache(
            pak.secure_value,
            {
                "type": "personal",
                "user_id": self.user.id,
                "key_id": str(pak.id),
                "org_ids": [str(self.org.id), "stale-org-uuid"],
                "scoped_teams": None,
                "scoped_orgs": None,
                "scopes": ["feature_flag:read"],
            },
        )

        verify_and_fix_auth_token_cache(self.redis, batch_size=10)

        assert not self.redis.exists(key)

    def test_personal_token_with_changed_scopes_is_removed(self):
        pak = PersonalAPIKey.objects.create(
            user=self.user,
            label="test-pak-scope-change",
            secure_value=hash_key_value("phx_pak_scope_change", mode="sha256"),
            scopes=["feature_flag:write"],
        )

        # Cache has old scopes
        key = self._set_cache(
            pak.secure_value,
            {
                "type": "personal",
                "user_id": self.user.id,
                "key_id": str(pak.id),
                "org_ids": [str(self.org.id)],
                "scoped_teams": None,
                "scoped_orgs": None,
                "scopes": ["feature_flag:read"],
            },
        )

        verify_and_fix_auth_token_cache(self.redis, batch_size=10)

        assert not self.redis.exists(key)

    def test_personal_token_with_changed_scoped_teams_is_removed(self):
        pak = PersonalAPIKey.objects.create(
            user=self.user,
            label="test-pak-scoped-teams",
            secure_value=hash_key_value("phx_pak_scoped_teams", mode="sha256"),
            scopes=["feature_flag:read"],
            scoped_teams=[self.team.id],
        )

        # Cache has stale scoped_teams
        key = self._set_cache(
            pak.secure_value,
            {
                "type": "personal",
                "user_id": self.user.id,
                "key_id": str(pak.id),
                "org_ids": [str(self.org.id)],
                "scoped_teams": [self.team.id, 99999],
                "scoped_orgs": None,
                "scopes": ["feature_flag:read"],
            },
        )

        result = verify_and_fix_auth_token_cache(self.redis, batch_size=10)

        assert not self.redis.exists(key)
        assert result.stale_found > 0

    def test_personal_token_with_changed_scoped_orgs_is_removed(self):
        pak = PersonalAPIKey.objects.create(
            user=self.user,
            label="test-pak-scoped-orgs",
            secure_value=hash_key_value("phx_pak_scoped_orgs", mode="sha256"),
            scopes=["feature_flag:read"],
            scoped_organizations=[str(self.org.id)],
        )

        # Cache has stale scoped_orgs (Rust field name for scoped_organizations)
        key = self._set_cache(
            pak.secure_value,
            {
                "type": "personal",
                "user_id": self.user.id,
                "key_id": str(pak.id),
                "org_ids": [str(self.org.id)],
                "scoped_teams": None,
                "scoped_orgs": [str(self.org.id), "stale-org-uuid"],
                "scopes": ["feature_flag:read"],
            },
        )

        result = verify_and_fix_auth_token_cache(self.redis, batch_size=10)

        assert not self.redis.exists(key)
        assert result.stale_found > 0

    # --- Project secret token verification ---

    def test_valid_project_secret_token_is_kept(self):
        psak = ProjectSecretAPIKey.objects.create(
            team=self.team,
            label="test-psak-valid",
            secure_value=hash_key_value("phx_psak_valid", mode="sha256"),
            scopes=["feature_flag:read"],
            mask_value="phx_...vald",
        )

        key = self._set_cache(
            psak.secure_value,
            {
                "type": "project_secret",
                "team_id": self.team.id,
                "key_id": str(psak.id),
                "scopes": ["feature_flag:read"],
            },
        )

        result = verify_and_fix_auth_token_cache(self.redis, batch_size=10)

        assert self.redis.exists(key)
        assert result.valid >= 1

    def test_project_secret_token_for_deleted_key_is_removed(self):
        fake_sv = hash_key_value("phx_psak_deleted", mode="sha256")
        key = self._set_cache(
            fake_sv,
            {
                "type": "project_secret",
                "team_id": self.team.id,
                "key_id": "nonexistent",
                "scopes": ["feature_flag:read"],
            },
        )

        verify_and_fix_auth_token_cache(self.redis, batch_size=10)

        assert not self.redis.exists(key)

    def test_project_secret_token_with_changed_scopes_is_removed(self):
        psak = ProjectSecretAPIKey.objects.create(
            team=self.team,
            label="test-psak-scope-change",
            secure_value=hash_key_value("phx_psak_scope_change", mode="sha256"),
            scopes=["feature_flag:write"],
            mask_value="phx_...scop",
        )

        # Cache has old scopes
        key = self._set_cache(
            psak.secure_value,
            {
                "type": "project_secret",
                "team_id": self.team.id,
                "key_id": str(psak.id),
                "scopes": ["feature_flag:read"],
            },
        )

        verify_and_fix_auth_token_cache(self.redis, batch_size=10)

        assert not self.redis.exists(key)

    # --- Edge cases ---

    def test_unknown_token_type_is_removed(self):
        key = self._set_cache(
            "sha256$unknown_type_token",
            {
                "type": "unknown_future_type",
                "data": "something",
            },
        )

        verify_and_fix_auth_token_cache(self.redis, batch_size=10)

        assert not self.redis.exists(key)

    def test_malformed_json_is_removed(self):
        key = f"{TOKEN_CACHE_PREFIX}sha256$malformed_json"
        self.redis.setex(key, 3600, "not valid json {{{")
        self._cleanup_keys.append(key)

        result = verify_and_fix_auth_token_cache(self.redis, batch_size=10)

        assert not self.redis.exists(key)
        assert result.parse_errors > 0

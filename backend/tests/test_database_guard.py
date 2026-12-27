"""The configuration checks that keep destructive tests away from the application database."""

import pytest

from tests.database_guard import UnsafeTestDatabaseError, configured_test_database


def test_valid_configuration_is_accepted() -> None:
    assert configured_test_database("knowledge_platform", "knowledge_platform_test") == (
        "knowledge_platform_test"
    )


@pytest.mark.parametrize(
    ("app_db", "test_db", "reason"),
    [
        ("knowledge_platform", "", "TEST_POSTGRES_DB is not set"),
        ("", "knowledge_platform_test", "POSTGRES_DB is not set"),
        ("app_test", "app_test", "must differ"),
        ("app", "postgres", "system database"),
        ("app", "template0", "system database"),
        ("app", "template1", "system database"),
        ("app", "knowledge_platform", "end with _test"),
        ("app", "test_app", "end with _test"),
    ],
)
def test_unsafe_configuration_is_refused(app_db: str, test_db: str, reason: str) -> None:
    with pytest.raises(UnsafeTestDatabaseError, match=reason):
        configured_test_database(app_db, test_db)

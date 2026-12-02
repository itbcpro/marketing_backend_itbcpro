import pytest
from django.db import transaction


@pytest.fixture(autouse=True)
def _run_commit_hooks_at_once(monkeypatch):
    """Tests run inside one transaction, so on_commit hooks would never fire; run them now."""
    monkeypatch.setattr(transaction, "on_commit", lambda func, *args, **kwargs: func())


@pytest.fixture(autouse=True)
def _postpaid_unless_a_test_says_otherwise(settings):
    """These tests describe invoicing; the prepaid wallet is the default in production."""
    settings.CRM_DEFAULT_BILLING_MODE = "postpaid"

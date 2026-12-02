import pytest
from django.db import transaction


@pytest.fixture(autouse=True)
def _run_commit_hooks_at_once(monkeypatch):
    """Tests run inside one transaction, so on_commit hooks would never fire; run them now."""
    monkeypatch.setattr(transaction, "on_commit", lambda func, *args, **kwargs: func())


@pytest.fixture(autouse=True)
def _no_real_twilio(monkeypatch):
    """Saving credentials asks Twilio to confirm them; tests answer from the simulator instead."""
    from crm.sms import services as sms_services
    from crm.sms.simulator import SimulatedTwilio

    if sms_services.transport_factory is None:
        monkeypatch.setattr(sms_services, "transport_factory", SimulatedTwilio().transport)

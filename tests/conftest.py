import pytest
import sentry_sdk
from django.conf import settings


def pytest_configure():
    settings.configure(
        SECRET_KEY="...",
        ROOT_URLCONF="tests.urls",
        MIDDLEWARE=[
            "dogslow_sentry.WatchdogMiddleware",
        ],
        TEMPLATES=[
            {
                "BACKEND": "django.template.backends.django.DjangoTemplates",
                "DIRS": [],
                "APP_DIRS": True,
            }
        ],
    )


@pytest.fixture(autouse=True)
def clean_sentry_state():
    """
    Isolate every test from Sentry SDK global state.

    ``sentry_sdk.init()`` installs a client on the global scope; without
    this fixture, a test that initializes Sentry leaks an active client
    (and scope tags) into every test that runs afterwards, making results
    order-dependent.
    """
    global_scope = sentry_sdk.get_global_scope()
    old_client = getattr(global_scope, "client", None)
    try:
        current_scope = sentry_sdk.Scope.get_current_scope()
        old_tags = dict(current_scope._tags)
    except AttributeError:
        current_scope = None
    yield
    global_scope.client = old_client
    if current_scope is not None:
        try:
            current_scope._tags.clear()
            current_scope._tags.update(old_tags)
        except AttributeError:
            pass


@pytest.fixture
def capture_events(monkeypatch):
    """
    Inspired by `capture_exceptions()` from
    https://github.com/getsentry/sentry-python/blob/master/tests/conftest.py
    SPDX License: BSD-2-Clause
    """

    def inner():
        events = []

        if hasattr(sentry_sdk.Scope, "capture_event"):
            # Sentry versions >=1.40
            patch_class = sentry_sdk.Scope
        else:
            patch_class = sentry_sdk.Hub

        old_capture_event = patch_class.capture_event

        def capture_event(self, event, hint=None, *args, **kwargs):
            events.append(event)
            return old_capture_event(self, event, hint=hint, *args, **kwargs)

        monkeypatch.setattr(patch_class, "capture_event", capture_event)
        return events

    return inner
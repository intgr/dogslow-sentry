import sys
import datetime
import logging
import time
import _thread as thread

import pytest
import sentry_sdk
from django.core.exceptions import MiddlewareNotUsed
from django.test import RequestFactory

import dogslow_sentry
from dogslow_sentry.timer import Timer, TimerTask


def test_stack():
    my_variable = "aaaabbbbccccdddd"
    frame = sys._current_frames()[thread.get_ident()]
    stack_rendered = dogslow_sentry.stack(frame, with_locals=True)
    assert my_variable in stack_rendered


def test_stack_without_locals():
    my_variable = "aaaabbbbccccdddd"
    frame = sys._current_frames()[thread.get_ident()]
    stack_rendered = dogslow_sentry.stack(frame, with_locals=False)
    assert my_variable not in stack_rendered


def test_stack_missing_source_line():
    """Frames whose source can't be read still render a header, no line."""
    captured = []
    code = compile(
        "captured.append(sys._current_frames()[thread.get_ident()])",
        "<fake-file>",
        "exec",
    )
    exec(code, {"captured": captured, "sys": sys, "thread": thread})
    (frame,) = captured
    rendered = dogslow_sentry.stack(frame)
    assert "<fake-file>" in rendered
    assert "captured.append" not in rendered


def test_surrogates(settings):
    frame = sys._current_frames()[thread.get_ident()]
    settings.DOGSLOW_STACK_VARS = False
    # If the bug is present, this will cause a UnicodeEncodeError:
    stack_rendered = dogslow_sentry.WatchdogMiddleware._compose_output(
        frame,
        req_string=u"GET \udcee hahaha",
        started=datetime.datetime.now(),
        thread_id=thread.get_ident(),
    )
    assert b"\xed\xb3\xae" in stack_rendered


def test_stack_with_locals_setting(settings):
    """DOGSLOW_STACK_VARS=True renders the local-variables section."""
    settings.DOGSLOW_STACK_VARS = True
    frame = sys._current_frames()[thread.get_ident()]
    my_variable = "aaaabbbbccccdddd"
    output = dogslow_sentry.WatchdogMiddleware._compose_output(
        frame,
        req_string="GET /",
        started=datetime.datetime.now(),
        thread_id=thread.get_ident(),
    ).decode("utf-8", "replace")
    assert "Full backtrace with local variables:" in output
    assert my_variable in output


def test_stack_locals_format_failure(monkeypatch):
    """If rendering local variables raises, fall back to a placeholder."""
    real_spformat = dogslow_sentry.spformat

    def boom(obj, depth=None):
        # The local-variables section calls spformat(localvars) without
        # depth; the Arguments section calls spformat(v, depth=1). Break
        # only the former, so ancestor frames still render.
        if depth is None:
            raise RuntimeError("pprint exploded")
        return real_spformat(obj, depth=depth)

    monkeypatch.setattr(dogslow_sentry, "spformat", boom)

    def inner():
        some_local = "aaaabbbbccccdddd"
        frame = sys._current_frames()[thread.get_ident()]
        return dogslow_sentry.stack(frame, with_locals=True)

    rendered = inner()
    assert "failed to format local variables" in rendered
    assert "aaaabbbbccccdddd" not in rendered


def test_safe_pretty_printer_bad_repr():
    class Bad:
        def __repr__(self):
            raise ValueError("no repr for you")

    printer = dogslow_sentry.SafePrettyPrinter()
    text, read_only, recursive = printer.format(Bad(), None, 3, 0)
    assert text.endswith("(bad repr)>")
    assert read_only is True
    assert recursive is False


def test_frames_to_traceback():
    def inner():
        frame = sys._current_frames()[thread.get_ident()]
        return dogslow_sentry.frames_to_traceback(
            frame, __file__, "test_frames_to_traceback"
        )

    tb = inner()
    assert tb is not None
    # Traceback is built from the given frame up to (and including) the
    # frame matching until_file/until_func.
    assert tb.tb_frame.f_code.co_name == "test_frames_to_traceback"


def test_frames_to_traceback_none():
    assert dogslow_sentry.frames_to_traceback(None, "a", "b") is None


def test_middleware_not_used(settings):
    settings.DOGSLOW = False
    with pytest.raises(MiddlewareNotUsed):
        dogslow_sentry.WatchdogMiddleware(get_response=lambda r: None)


def test_middleware_for_fast_request(settings, client, tmpdir):
    settings.DOGSLOW_TIMER = 5
    settings.DOGSLOW_OUTPUT = str(tmpdir)
    resp = client.get("/")
    assert resp.status_code == 200

    assert len(tmpdir.listdir()) == 0


def test_middleware_for_slow_request(settings, client, tmpdir):
    settings.DOGSLOW_TIMER = 0
    settings.DOGSLOW_OUTPUT = str(tmpdir)
    resp = client.get("/slow")
    assert resp.status_code == 200

    assert len(tmpdir.listdir()) == 1
    (logfile,) = tmpdir.listdir()
    content = logfile.read()
    assert content.startswith("Undead request intercepted")


def test_middleware_for_exempt_url(settings, client, tmpdir):
    """URLs named in DOGSLOW_IGNORE_URLS never get a watchdog timer."""
    settings.DOGSLOW_TIMER = 0
    settings.DOGSLOW_OUTPUT = str(tmpdir)
    settings.DOGSLOW_IGNORE_URLS = ["slow_exempt"]
    # The view is slow: if exemption were broken, the watchdog would fire
    # during the request and write a report.
    resp = client.get("/slow-exempt")
    assert resp.status_code == 200
    assert resp.content == b"SLOW-EXEMPT"
    time.sleep(0.2)
    assert len(tmpdir.listdir()) == 0


def test_middleware_ignore_urls_no_match(settings, client, tmpdir):
    """A non-matching ignore list still watches the request."""
    settings.DOGSLOW_TIMER = 0
    settings.DOGSLOW_OUTPUT = str(tmpdir)
    settings.DOGSLOW_IGNORE_URLS = ["some_other_name"]
    resp = client.get("/slow")
    assert resp.status_code == 200

    assert len(tmpdir.listdir()) == 1


def test_middleware_unresolved_url_is_not_exempt(settings, client, tmpdir, monkeypatch):
    """A URL that doesn't resolve (Resolver404) is treated as not exempt."""
    from django.urls import Resolver404

    settings.DOGSLOW_TIMER = 0
    settings.DOGSLOW_OUTPUT = str(tmpdir)
    settings.DOGSLOW_IGNORE_URLS = ["exempt"]

    def boom(path):
        raise Resolver404({"path": path})

    # Force the middleware down its resolve() path with an unresolvable URL.
    monkeypatch.setattr(dogslow_sentry, "resolve", boom)
    resp = client.get("/slow")
    assert resp.status_code == 200
    assert len(tmpdir.listdir()) == 1


def test_query_string_in_report(settings, client, tmpdir):
    """The request line in the report includes the query string."""
    settings.DOGSLOW_TIMER = 0
    settings.DOGSLOW_OUTPUT = str(tmpdir)
    resp = client.get("/slow?foo=bar&baz=1")
    assert resp.status_code == 200

    (logfile,) = tmpdir.listdir()
    content = logfile.read()
    # Assert on the request line specifically: the query string also shows
    # up in the rendered stack trace (the test client call site), which
    # would make a weaker assertion pass even if the request line dropped
    # the query string.
    request_line = next(
        line for line in content.splitlines() if line.startswith("GET ")
    )
    assert request_line == "GET http://None/slow?foo=bar&baz=1"


def test_email_to_single_address(settings, client, mailoutbox):
    settings.DOGSLOW_TIMER = 0
    settings.DOGSLOW_EMAIL_FROM = "sender@example.com"
    settings.DOGSLOW_EMAIL_TO = "recipient@example.com"

    resp = client.get("/slow")
    assert resp.status_code == 200

    assert len(mailoutbox) == 1
    assert mailoutbox[0].from_email == "sender@example.com"
    assert mailoutbox[0].body.startswith("Undead request")
    assert mailoutbox[0].to == ["recipient@example.com"]


def test_email_to_multiple_addresses(settings, client, mailoutbox):
    settings.DOGSLOW_TIMER = 0
    settings.DOGSLOW_EMAIL_FROM = "sender@example.com"
    settings.DOGSLOW_EMAIL_TO = [
        "recipient1@example.com",
        "recipient2@example.com",
        "recipient3@example.com",
    ]

    resp = client.get("/slow")
    assert resp.status_code == 200

    assert len(mailoutbox) == 1
    assert mailoutbox[0].from_email == "sender@example.com"
    assert mailoutbox[0].body.startswith("Undead request")
    assert mailoutbox[0].to == [
        "recipient1@example.com",
        "recipient2@example.com",
        "recipient3@example.com",
    ]


def test_log_to_custom_logger(settings, client, caplog):
    settings.DOGSLOW_TIMER = 0
    settings.DOGSLOW_LOGGER = "dogslow1234"

    resp = client.get("/slow")
    assert resp.status_code == 200

    assert len(caplog.records) == 1
    rec = caplog.records[0]
    assert rec.name == "dogslow1234"
    assert rec.levelname == "WARNING"
    assert rec.msg.startswith("Slow request: ")


def test_log_to_sentry(settings, client, capture_events):
    settings.DOGSLOW_TIMER = 0.2
    settings.DOGSLOW_SENTRY = True

    sentry_sdk.init()
    events = capture_events()

    resp = client.get("/slow")
    assert resp.status_code == 200
    assert len(events) == 1

    (event,) = events
    assert event["exception"]
    assert len(event["exception"]["values"]) == 1

    (exception,) = event["exception"]["values"]
    assert exception["type"] == "DogslowLog"
    assert exception["value"] == "Slow request: GET /slow"
    # NB! The original test also asserted the exact stack-trace frames
    # ("too racy?" per its own XXX comment): DOGSLOW_TIMER is truncated to
    # int seconds, so the watchdog fires ~immediately and the captured
    # frames depend on where the request thread happens to be. Frame
    # reconstruction is covered deterministically by test_frames_to_traceback.
    assert exception["stacktrace"]


def test_process_exception_cancels_timer(settings, tmpdir):
    """process_exception() cancels a pending watchdog and returns None."""
    settings.DOGSLOW_TIMER = 5
    settings.DOGSLOW_OUTPUT = str(tmpdir)

    middleware = dogslow_sentry.WatchdogMiddleware(get_response=lambda r: None)
    request = RequestFactory().get("/slow")
    middleware.process_request(request)
    assert hasattr(request, "dogslow")

    result = middleware.process_exception(request, ValueError("boom"))
    assert result is None
    assert not hasattr(request, "dogslow")


def test_peek_failure_is_logged(caplog):
    """A failing peek() logs instead of raising into the timer thread."""
    caplog.set_level(logging.ERROR)

    # A thread id that doesn't exist -> KeyError inside peek().
    # NB! Positional call: the fourth parameter's name differs between the
    # Hub-based and scope-based Sentry integrations; positionally it is the
    # same "no Sentry context" argument.
    dogslow_sentry.WatchdogMiddleware.peek(
        None, 999999, datetime.datetime.now(), None
    )
    assert any("Dogslow failed" in r.message for r in caplog.records)


def test_cancel_failure_is_logged(caplog):
    """_cancel() logs exceptions instead of propagating them."""
    caplog.set_level(logging.ERROR)
    middleware = dogslow_sentry.WatchdogMiddleware(get_response=lambda r: None)
    middleware.timer = None  # force AttributeError inside _cancel

    request = RequestFactory().get("/")
    request.dogslow = TimerTask(lambda: None)
    middleware._cancel(request)
    assert any("Failed to cancel Dogslow timer" in r.message for r in caplog.records)


# --- timer unit tests ---


def test_timer_task_runs():
    result = []
    task = TimerTask(result.append, "x")
    assert not task.is_finished()
    task.run()
    assert result == ["x"]
    assert task.is_finished()


def test_timer_task_swallows_exception(caplog):
    caplog.set_level(logging.ERROR)

    def boom():
        raise ValueError("task exploded")

    task = TimerTask(boom)
    task.run()  # must not raise
    # (must not raise)
    assert task.is_finished()
    assert any("TimerTask failed" in r.message for r in caplog.records)


def _wait_until(predicate, timeout=5):
    deadline = datetime.datetime.now() + datetime.timedelta(seconds=timeout)
    while not predicate() and datetime.datetime.now() < deadline:
        time.sleep(0.01)
    return predicate()


def test_timer_run_later_and_cancel():
    timer = Timer()
    timer.start()
    try:
        result = []
        task = timer.run_later(result.append, 0.05, "done")
        assert _wait_until(task.is_finished)
        assert result == ["done"]

        # Cancelling a pending task prevents execution.
        cancelled = timer.run_later(result.append, 30, "never")
        timer.cancel(cancelled)
        assert cancelled.is_finished() is False
        time.sleep(0.1)
        assert result == ["done"]
    finally:
        timer.shutdown()
        timer.join(timeout=5)


def test_timer_shutdown_rejects_new_jobs():
    timer = Timer()
    timer.start()
    timer.shutdown()
    timer.join(timeout=5)
    assert not timer.is_alive()
    with pytest.raises(RuntimeError):
        timer.run_later(lambda: None, 0)


def test_timer_get_sleep_time():
    timer = Timer()
    assert timer._get_sleep_time() == 0
    timer._jobs = [(TimerTask(lambda: None), time.time() + 200)]
    assert 190 < timer._get_sleep_time() <= 200
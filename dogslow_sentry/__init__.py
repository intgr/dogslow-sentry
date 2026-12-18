from datetime import timezone, datetime
import inspect
import logging
import threading
import os
import pprint
import socket
import sys
import tempfile
from types import FrameType, TracebackType
from typing import Any, Callable, Optional, Union
import _thread as thread
import linecache

from django.conf import settings
from django.core.exceptions import MiddlewareNotUsed
from django.core.mail.message import EmailMessage
from django.http import HttpRequest

# HttpResponseBase is not exported from django.http until Django 4.1;
# import it from django.http.response so Django 3.2/4.0 keep working.
from django.http.response import HttpResponseBase
from django.urls import resolve, Resolver404
import sentry_sdk

from dogslow_sentry.timer import Timer


# Django middleware contract (get_response passed by the handler, may be
# None for middleware used standalone in tests).
GetResponse = Callable[[HttpRequest], Any]

# exc_info as accepted by logging and Sentry: (type, value, traceback)
ExcInfo = tuple[type[BaseException], BaseException, Optional[TracebackType]]

_sentinel: Any = object()


def safehasattr(obj: Any, name: str) -> bool:
    return getattr(obj, name, _sentinel) is not _sentinel


def utcnow() -> datetime:
    return datetime.now(tz=timezone.utc)


class SafePrettyPrinter(pprint.PrettyPrinter):
    def format(
        self, obj: Any, context: Any, maxlevels: int, level: int
    ) -> tuple[str, bool, bool]:
        try:
            return super().format(obj, context, maxlevels, level)
        except Exception:
            return object.__repr__(obj)[:-1] + " (bad repr)>", True, False


def spformat(obj: Any, depth: Optional[int] = None) -> str:
    return SafePrettyPrinter(indent=1, width=76, depth=depth).pformat(obj)


def formatvalue(v: Any) -> str:
    s = spformat(v, depth=1).replace("\n", "")
    if len(s) > 250:
        s = object.__repr__(v)[:-1] + " (really long repr)>"
    return "=" + s


def stack(f: Optional[FrameType], with_locals: bool = False) -> str:
    limit = getattr(sys, "tracebacklimit", None)

    frames: list[
        tuple[
            str,
            int,
            str,
            Optional[str],
            dict[str, Any],
            inspect.ArgInfo,
        ]
    ] = []
    n = 0
    while f is not None and (limit is None or n < limit):
        lineno, co = f.f_lineno, f.f_code
        name, filename = co.co_name, co.co_filename
        args = inspect.getargvalues(f)

        linecache.checkcache(filename)
        line: Optional[str] = linecache.getline(filename, lineno, f.f_globals)
        if line:
            line = line.strip()

        frames.append((filename, lineno, name, line, f.f_locals, args))
        f = f.f_back
        n += 1
    frames.reverse()

    out = []
    for filename, lineno, name, line, localvars, argvalues in frames:
        out.append('  File "%s", line %d, in %s' % (filename, lineno, name))
        if line:
            out.append("    %s" % line.strip())

        if with_locals:
            argstr = inspect.formatargvalues(
                formatvalue=formatvalue, *argvalues
            )
            out.append("\n      Arguments: %s%s" % (name, argstr))

        if with_locals and localvars:
            out.append("      Local variables:\n")
            try:
                reprs = spformat(localvars)
            except Exception:
                reprs = "failed to format local variables"
            out += ["      " + l for l in reprs.splitlines()]
            out.append("")
    res = "\n".join(out)
    if isinstance(res, bytes):
        res = res.decode("utf-8", "replace")
    return res


class DogslowLog(BaseException):
    """Fake exception class for the reporting the stack trace to Sentry."""


def frames_to_traceback(
    frame: Optional[FrameType], until_file: str, until_func: str
) -> Optional[TracebackType]:
    """Convert stack frames into traceback, which can be handled by Sentry."""
    tb = None
    while frame is not None:
        # No point to trace further than the middleware itself
        tb = TracebackType(tb, frame, frame.f_lasti, frame.f_lineno)
        if (
            frame.f_code.co_filename == until_file
            and frame.f_code.co_name == until_func
        ):
            break
        frame = frame.f_back
    return tb


class WatchdogMiddleware:
    get_response: Optional[GetResponse]
    interval: float
    timer: Optional[Timer]
    timer_init_lock: threading.Lock

    def __init__(self, get_response: Optional[GetResponse] = None) -> None:
        if not getattr(settings, "DOGSLOW", True):
            raise MiddlewareNotUsed
        else:
            self.get_response = get_response
            # NB! Not int(): sub-second values like DOGSLOW_TIMER=0.2 are valid
            # (run_later takes a float timeout); truncating broke them.
            self.interval = float(getattr(settings, "DOGSLOW_TIMER", 25))
            # Django inits middleware when application starts
            # (it used to do this only when the first request is served).
            # uWSGI pre-forking prevents the timer from working properly
            # so we have to postpone the actual thread initialization
            self.timer = None
            self.timer_init_lock = threading.Lock()

    @staticmethod
    def _log_to_custom_logger(
        logger_name: str, exc_info: ExcInfo, req_string: str
    ) -> None:
        log_level = getattr(settings, "DOGSLOW_LOG_LEVEL", "WARNING")
        log_level = logging.getLevelName(log_level)
        logger = logging.getLogger(logger_name)

        msg = "Slow request: %s" % (req_string,)
        logger.log(log_level, msg, exc_info=exc_info)

    @staticmethod
    def _log_to_sentry_sdk(
        exc_info: ExcInfo, request: HttpRequest, hub: sentry_sdk.Hub
    ) -> None:
        # Copy Sentry Hub from original request thread
        with sentry_sdk.Hub(hub) as hub:
            # 'fingerprint' determines the behavior for grouping events.
            # Stack trace is not useful, as Dogslow will likely hit different
            # code every time.
            # {{ transaction }} is URL with placeholders, e.g. "/blog/{post_id}"
            hub.capture_exception(
                exc_info,
                level="warning",
                fingerprint=["{{ transaction }}", request.method],
            )

    @staticmethod
    def _log_to_email(
        email_to: Union[str, tuple[str, ...], list[str]],
        email_from: str,
        output: bytes,
        req_string: str,
    ) -> None:
        recipients: Union[tuple[str, ...], list[str]]
        if isinstance(email_to, str):
            # Looks like a string, but EmailMessage expects a sequence.
            recipients = (email_to,)
        else:
            recipients = email_to
        em = EmailMessage(
            "Slow Request Watchdog: %s" % req_string,
            output.decode("utf-8", "replace"),
            email_from,
            recipients,
        )
        em.send(fail_silently=True)

    @staticmethod
    def _log_to_file(output: bytes) -> None:
        fd, fn = tempfile.mkstemp(
            prefix="slow_request_",
            suffix=".log",
            dir=getattr(settings, "DOGSLOW_OUTPUT", tempfile.gettempdir()),
        )
        try:
            os.write(fd, output)
        finally:
            os.close(fd)

    @staticmethod
    def _compose_output(
        frame: Optional[FrameType], req_string: str, started: datetime, thread_id: int
    ) -> bytes:
        output = (
            "Undead request intercepted at: %s\n\n"
            "%s\n"
            "Hostname:   %s\n"
            "Thread ID:  %d\n"
            "Process ID: %d\n"
            "Started:    %s\n\n"
            % (
                utcnow().strftime("%Y-%m-%d %H:%M:%S %Z"),
                req_string,
                socket.gethostname(),
                thread_id,
                os.getpid(),
                started.strftime("%Y-%m-%d %H:%M:%S %Z"),
            )
        )
        output += stack(frame, with_locals=False)
        output += "\n\n"
        stack_vars = getattr(settings, "DOGSLOW_STACK_VARS", False)
        if not stack_vars:
            # no local stack variables
            output += (
                "This report does not contain the local stack "
                "variables.\n"
                "To enable this (very verbose) information, add "
                "this to your Django settings:\n"
                "  DOGSLOW_STACK_VARS = True\n"
            )
        else:
            output += "Full backtrace with local variables:"
            output += "\n\n"
            output += stack(frame, with_locals=True)
        return output.encode("utf-8", errors="surrogatepass")

    @staticmethod
    def peek(
        request: HttpRequest,
        thread_id: int,
        started: datetime,
        sentry_hub: Optional[sentry_sdk.Hub],
    ) -> None:
        try:
            frame = sys._current_frames()[thread_id]

            req_string = "%s %s://%s%s" % (
                request.META.get("REQUEST_METHOD"),
                request.META.get("wsgi.url_scheme", "http"),
                request.META.get("HTTP_HOST"),
                request.META.get("PATH_INFO"),
            )
            query_string = request.META.get("QUERY_STRING", "")
            if query_string:
                req_string += "?" + query_string

            output = WatchdogMiddleware._compose_output(
                frame, req_string, started, thread_id
            )

            # dump to file:
            log_to_file = getattr(settings, "DOGSLOW_LOG_TO_FILE", True)
            if log_to_file:
                WatchdogMiddleware._log_to_file(output)

            # and email?
            email_to = getattr(settings, "DOGSLOW_EMAIL_TO", None)
            email_from = getattr(settings, "DOGSLOW_EMAIL_FROM", None)

            if email_to is not None and email_from is not None:
                WatchdogMiddleware._log_to_email(
                    email_to, email_from, output, req_string
                )

            # Construct fake exception for attaching the traceback to
            exc = DogslowLog(f"Slow request: {request.method} {request.path_info}")
            # Reconstruct traceback for Sentry
            tb = frames_to_traceback(frame, __file__, "__call__")
            # exc_info is Tuple[Type[BaseException], BaseException, TracebackType]
            exc_info = (type(exc), exc, tb)

            # and a custom logger:
            logger_name = getattr(settings, "DOGSLOW_LOGGER", None)
            if logger_name is not None:
                WatchdogMiddleware._log_to_custom_logger(
                    logger_name, exc_info, req_string
                )

            # This is passed only if DOGSLOW_SENTRY was enabled
            if sentry_hub is not None:
                WatchdogMiddleware._log_to_sentry_sdk(exc_info, request, sentry_hub)

        except Exception:
            logging.exception("Dogslow failed")

    def _is_exempt(self, request: HttpRequest) -> bool:
        """
        Returns True if this request's URL resolves to a url pattern whose
        name is listed in settings.DOGSLOW_IGNORE_URLS.
        """
        exemptions = getattr(settings, "DOGSLOW_IGNORE_URLS", ())
        if exemptions:
            try:
                match = resolve(request.META.get("PATH_INFO", ""))
            except Resolver404:
                return False
            return bool(match) and (match.url_name in exemptions)
        else:
            return False

    def process_request(self, request: HttpRequest) -> None:
        if not self._is_exempt(request):
            self._ensure_timer_initialized()
            assert self.timer is not None

            sentry_hub: Optional[sentry_sdk.Hub] = None
            if getattr(settings, "DOGSLOW_SENTRY", False):
                # To inherit Sentry context from the original request thread,
                # we pass along Hub.current. See:
                # https://forum.sentry.io/t/scopes-and-multithreading-in-python/5180
                sentry_hub = sentry_sdk.Hub.current

            # "dogslow" is a middleware-owned attribute on the request;
            # Django's HttpRequest type doesn't declare it, so use setattr.
            setattr(
                request,
                "dogslow",
                self.timer.run_later(
                    WatchdogMiddleware.peek,
                    self.interval,
                    request,
                    thread.get_ident(),
                    utcnow(),
                    sentry_hub,
                ),
            )

    def _ensure_timer_initialized(self) -> None:
        if not self.timer:
            with self.timer_init_lock:
                # Double-checked locking reduces lock acquisition overhead
                if not self.timer:
                    self.timer = Timer()
                    self.timer.daemon = True
                    self.timer.start()

    def _cancel(self, request: HttpRequest) -> None:
        try:
            if safehasattr(request, "dogslow"):
                assert self.timer is not None
                self.timer.cancel(getattr(request, "dogslow"))
                delattr(request, "dogslow")
        except Exception:
            logging.exception("Failed to cancel Dogslow timer")

    def process_response(
        self, request: HttpRequest, response: HttpResponseBase
    ) -> HttpResponseBase:
        self._cancel(request)
        return response

    def process_exception(
        self, request: HttpRequest, exception: BaseException
    ) -> None:
        self._cancel(request)

    def __call__(self, request: HttpRequest) -> HttpResponseBase:
        self.process_request(request)

        assert self.get_response is not None
        response = self.get_response(request)

        return self.process_response(request, response)

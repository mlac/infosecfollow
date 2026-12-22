"""Security hardening helpers for infosecfollow, stdlib only.

Defense-in-depth measures against the one untrusted input the pipeline
ingests — third-party feed content and the servers behind feed URLs:

1. safe_open / SafeRedirectHandler: refuse outbound HTTP(S) requests (and
   redirects) whose host resolves to a private, loopback, link-local,
   carrier-grade-NAT, or otherwise non-public address. Blocks the common SSRF
   case where a hijacked feed domain redirects to an internal service, a
   tailnet host, or a cloud metadata endpoint (169.254.169.254) whose contents
   would otherwise be summarized into the public briefing.

2. time_limit + read_bounded: bound a whole request in wall-clock time and in
   bytes. urllib's timeout bounds each socket operation, not the whole
   transfer, so a server that trickles one byte every few seconds could
   otherwise hold a worker (and the whole scheduler) indefinitely. time_limit
   covers the TLS handshake, status line, headers, redirects, and body by
   shutting the connection down when the time is up.

3. safe_fromstring: parse RSS/Atom/RDF with DTDs and entity declarations
   forbidden, defeating "billion laughs"/entity-expansion denial of service.
   The five predefined XML entities (&amp; &lt; &gt; &quot; &apos;) are not
   DTD-declared, so real feeds keep parsing; only the attack vector is refused.

4. public_error: the text of a failure that may appear on the public page. A
   remote server controls the wording of many exceptions (the HTTP reason
   phrase, a bogus status line), so only messages this engine wrote pass.

Honest limitation (item 1): the host check resolves the name and inspects the
addresses, then a separate connection is made, so a determined DNS-rebind
(TOCTOU) can still slip through. Pinning the connection to the vetted IP with a
Host header would close that, but is more than this is worth; the check stops
the realistic cases.
"""

import ipaddress
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from xml.etree.ElementTree import TreeBuilder
from xml.parsers import expat

ALLOWED_SCHEMES = ("http", "https")
READ_CHUNK = 64 * 1024


class PublicError(ValueError):
    """A failure whose message this engine composed, with no remote text in it,
    so public_error may relay it to the page."""


class BlockedURLError(ValueError):
    """Raised when a URL's scheme or resolved address is not allowed."""


class ForbiddenXMLError(ValueError):
    """Raised when a feed declares a DTD or entities (DoS/XXE vector)."""


class ResponseTooLargeError(ValueError):
    """Raised when a response exceeds the byte cap."""


class ResponseTooSlowError(TimeoutError):
    """Raised when a response is not fully read before its wall-clock deadline."""


def public_error(exc):
    """Publishable text for a failed fetch. Feed Health prints it on the public
    page, so anything a remote server could have worded is reduced to a status
    code or a class name; callers log the full exception themselves."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, (PublicError, BlockedURLError, ForbiddenXMLError,
                        ResponseTooLargeError, ResponseTooSlowError)):
        return " ".join(str(exc).split())[:200]
    if isinstance(exc, expat.ExpatError):  # fixed expat wording plus a position
        return f"invalid XML: {exc}"[:200]
    if isinstance(exc, urllib.error.URLError) and isinstance(exc.reason, Exception):
        return f"connection failed ({type(exc.reason).__name__})"
    return type(exc).__name__


# --------------------------------------------------------------------- time limit

_active = threading.local()  # .limit: the time_limit in force on this thread


class time_limit:
    """Context manager bounding every request made inside it, on this thread, to
    `seconds` of wall-clock time in total. When the time is up the connection is
    shut down, which wakes any blocked read, and ResponseTooSlowError is raised
    on exit whatever that read did (a shut-down connection can look like a
    normal end of body, so the outcome is never inferred from it).

    Name resolution and the TCP connect are not interrupted; they have their own
    bounds, and a connection made after the limit is refused.
    """

    def __init__(self, seconds):
        self.seconds = seconds
        self.expired = False
        self._socks = []
        self._lock = threading.Lock()

    def __enter__(self):
        self._outer = getattr(_active, "limit", None)
        _active.limit = self
        self._timer = threading.Timer(self.seconds, self._expire)
        self._timer.daemon = True
        self._timer.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._timer.cancel()
        _active.limit = self._outer
        with self._lock:
            expired = self.expired
            for sock in self._socks:
                sock.close()
            self._socks = []
        if expired and (exc_type is None or issubclass(exc_type, Exception)):
            raise self._error() from None
        return False

    def _error(self):
        return ResponseTooSlowError(f"response not complete after {self.seconds}s")

    def _expire(self):
        with self._lock:
            self.expired = True
            for sock in self._socks:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass  # already disconnected

    def watch(self, sock):
        # Keep a duplicate descriptor: wrapping a socket in TLS detaches the
        # original object, but shutdown() on a duplicate acts on the connection.
        with self._lock:
            if self.expired:
                sock.close()
                raise self._error()
            self._socks.append(sock.dup())
        return sock


class _WatchedMixin:
    """Hand each new connection's socket to the time_limit in force, if any."""

    def do_open(self, http_class, req, **http_conn_args):
        limit = getattr(_active, "limit", None)
        if limit is None:
            return super().do_open(http_class, req, **http_conn_args)

        def connection(host, **kwargs):
            conn = http_class(host, **kwargs)
            create = conn._create_connection
            conn._create_connection = lambda *a, **k: limit.watch(create(*a, **k))
            return conn

        return super().do_open(connection, req, **http_conn_args)


class _HTTPHandler(_WatchedMixin, urllib.request.HTTPHandler):
    pass


class _HTTPSHandler(_WatchedMixin, urllib.request.HTTPSHandler):
    pass


# --------------------------------------------------------------------------- SSRF

def _address_blocked(ip):
    # `not is_global` catches the ranges the explicit predicates miss, notably
    # 100.64.0.0/10 (carrier-grade NAT, also Tailscale's address pool). The
    # explicit predicates are kept because is_global alone would admit a few
    # special-purpose ranges (e.g. 64:ff9b::/96 NAT64) that must stay blocked.
    # Deprecated IPv6 site-local (fec0::/10) and 6to4 (2002::/16, which can
    # embed a private IPv4 address) are named explicitly so the verdict does
    # not depend on the interpreter's ipaddress patch level.
    return (ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_reserved or ip.is_multicast or ip.is_unspecified
            or not ip.is_global
            or getattr(ip, "is_site_local", False)
            or (ip.version == 6 and ip.sixtofour is not None))


def validate_url(url):
    """Allow only http(s) URLs whose host resolves entirely to public addresses.

    Raises BlockedURLError otherwise. Every resolved address is checked, so a
    name that maps to even one private address is refused.
    """
    parts = urlsplit(url)
    if parts.scheme not in ALLOWED_SCHEMES:
        raise BlockedURLError(f"scheme {parts.scheme!r} not allowed: {url}")
    host = parts.hostname
    if not host:
        raise BlockedURLError(f"missing host: {url}")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError as exc:
        raise BlockedURLError(f"bad port in {url}: {exc}")
    try:
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise BlockedURLError(f"cannot resolve {host}: {exc}")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if _address_blocked(ip):
            # The address goes to the log only: error strings are published in
            # the site's Feed Health section, and a hijacked feed must not be
            # able to use them as an oracle for the LAN/tailnet address space.
            print(f"  blocked: {host} resolves to non-public address {ip}")
            raise BlockedURLError(f"{host} resolves to a non-public address")
    return url


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validate every redirect target before following it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            validate_url(newurl)
        except BlockedURLError as exc:
            # Log the target; publish only the fact. The redirect target is
            # attacker-chosen, so its name must not reach the public page.
            print(f"  blocked redirect: {exc}")
            raise BlockedURLError("redirect to a non-public address refused") from None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = urllib.request.build_opener(SafeRedirectHandler(), _HTTPHandler(), _HTTPSHandler())


def safe_open(req, timeout):
    """Drop-in for urllib.request.urlopen that vets the URL and all redirects.

    `req` is a urllib.request.Request (or a URL string). Returns the response,
    usable as a context manager exactly like urlopen. `timeout` bounds each
    socket operation; wrap the call and the read in time_limit to bound the
    whole request.
    """
    url = req.full_url if isinstance(req, urllib.request.Request) else req
    validate_url(url)
    return _opener.open(req, timeout=timeout)


def read_bounded(resp, max_bytes, deadline):
    """Read the whole response body, raising if it exceeds `max_bytes` or is not
    complete within `deadline` seconds of wall-clock time.

    Uses read1, which returns whatever one receive delivers. read(n) would
    block until n bytes arrived, so a slow-drip server could postpone the
    deadline check indefinitely. The headers have already been read by the time
    this runs; time_limit bounds those.
    """
    read = getattr(resp, "read1", None) or resp.read
    start = time.monotonic()
    chunks, total = [], 0
    while True:
        if time.monotonic() - start > deadline:
            raise ResponseTooSlowError(
                f"response not complete after {deadline}s ({total} bytes read)")
        chunk = read(READ_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise ResponseTooLargeError(f"response larger than {max_bytes} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


# --------------------------------------------------------------------------- XML

# expat reports namespaced names as "uri}local"; ElementTree's convention is
# "{uri}local", so prefix "{" whenever a namespace is present.
def _qname(name):
    return "{" + name if "}" in name else name


_XML_DECL_ENCODING = re.compile(rb"^\s*<\?xml[^>]*\bencoding\s*=", re.IGNORECASE)


def safe_fromstring(raw, encoding=None):
    """Parse RSS/Atom/RDF bytes into an ElementTree root with DTDs/entities
    forbidden. Output matches xml.etree.ElementTree.fromstring (namespaced tags
    as "{uri}local"); raises ForbiddenXMLError on any DTD or entity declaration.

    `encoding` is the transport-level charset (from the HTTP Content-Type). It
    is applied only when the document declares no encoding AND the bytes are
    not valid UTF-8: that is the Latin-1 feed expat would otherwise reject,
    while a UTF-8 body served with a stale charset header keeps parsing as
    the UTF-8 it is.
    """
    if isinstance(raw, str):
        raw = raw.encode("utf-8")
    raw = raw.lstrip(b"\xef\xbb\xbf\r\n\t ")  # tolerate a BOM/blank prolog (TribLive)
    if encoding and encoding.lower().replace("_", "-") not in ("utf-8", "utf8") \
            and not _XML_DECL_ENCODING.match(raw):
        try:
            raw.decode("utf-8")
        except UnicodeDecodeError:
            try:
                raw = raw.decode(encoding, "replace").encode("utf-8")
            except LookupError:
                pass  # unknown charset name: let expat try

    builder = TreeBuilder()
    parser = expat.ParserCreate(namespace_separator="}")
    parser.buffer_text = True

    def forbid(*args, **kwargs):
        raise ForbiddenXMLError("DTD or entity declarations are not allowed")

    parser.StartDoctypeDeclHandler = forbid
    parser.EntityDeclHandler = forbid
    parser.UnparsedEntityDeclHandler = forbid
    parser.ExternalEntityRefHandler = forbid

    def start(name, attrs):
        builder.start(_qname(name), {_qname(k): v for k, v in attrs.items()})

    parser.StartElementHandler = start
    parser.EndElementHandler = lambda name: builder.end(_qname(name))
    parser.CharacterDataHandler = builder.data
    parser.Parse(raw, True)
    return builder.close()

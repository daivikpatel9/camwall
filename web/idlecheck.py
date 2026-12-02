"""Can an idle page (e.g. Immich Kiosk) be shown inside camwall's wall page?

check(url, origin) fetches the URL's response headers (GET, 5 s timeout, up to
3 redirects, http/https only, no cookies, body never read) and looks at
X-Frame-Options and Content-Security-Policy frame-ancestors.

Returns {"reachable": bool, "embeddable": True | False | None, "reason": str,
         "warnings": [str], "status": int | None, "final_url": str | None}
embeddable None = cannot be determined (unreachable, odd headers).

SECURITY: this makes camwall fetch a URL typed by the user. By design it is an
admin-only LAN tool: the routes that call it require an admin session, and
private / LAN addresses must stay allowed because the idle page normally runs
on the LAN (Immich Kiosk next to camwall). Only the response headers are read
and nothing of the response body is ever returned to the caller.
"""
import http.client
import socket
import ssl
import urllib.parse

TIMEOUT = 5.0
MAX_REDIRECTS = 3
UA = "camwall idle-page check"

NOT_EMBEDDABLE = ("This page refuses to be shown inside another page, so the wall would be blank. "
                  "Immich Kiosk allows it by default; check that you entered the Immich Kiosk address, "
                  "not Immich itself.")


def _origin_of(url):
    p = urllib.parse.urlsplit(url)
    port = p.port or (443 if p.scheme == "https" else 80)
    return p.scheme.lower(), (p.hostname or "").lower(), port


def _source_allows(src, origin, target):
    """One CSP frame-ancestors source expression vs our origin (scheme, host, port)."""
    o_scheme, o_host, o_port = origin
    s = src.strip()
    low = s.lower()
    if low == "*":
        return True
    if low == "'none'":
        return False
    if low == "'self'":
        return origin == target
    if low.endswith(":") and "/" not in low:           # scheme source, e.g. "http:"
        return low[:-1] == o_scheme or (low == "http:" and o_scheme == "https")
    if low.startswith("'"):
        return False                                    # nonces etc. mean nothing here
    if "://" not in low:
        low = o_scheme + "://" + low
    try:
        p = urllib.parse.urlsplit(low)
        host = p.hostname or ""
        port = p.port
    except ValueError:
        return False
    if p.scheme != o_scheme and not (p.scheme == "http" and o_scheme == "https"):
        return False
    if host.startswith("*."):
        if not o_host.endswith(host[1:]):
            return False
    elif host != o_host:
        return False
    if ":*" in low.split("://", 1)[1].split("/", 1)[0]:
        return True
    want = port or (443 if p.scheme == "https" else 80)
    return want == o_port


def frame_verdict(headers, origin, target):
    """(embeddable True/False/None, reason) from response headers."""
    xfo = ", ".join(v for k, v in headers if k.lower() == "x-frame-options").strip().upper()
    csps = [v for k, v in headers if k.lower() == "content-security-policy"]
    ancestors = None
    for csp in csps:
        for directive in csp.split(";"):
            parts = directive.strip().split()
            if parts and parts[0].lower() == "frame-ancestors":
                ancestors = parts[1:]
                break
        if ancestors is not None:
            break
    if ancestors is not None:   # frame-ancestors overrides X-Frame-Options in current browsers
        if any(_source_allows(s, origin, target) for s in ancestors):
            return True, "The page allows being shown inside camwall."
        return False, NOT_EMBEDDABLE + " (Content-Security-Policy frame-ancestors " + " ".join(ancestors)[:80] + ")"
    if xfo:
        first = xfo.split(",")[0].strip()
        if first == "DENY":
            return False, NOT_EMBEDDABLE + " (X-Frame-Options: DENY)"
        if first == "SAMEORIGIN":
            if origin == target:
                return True, "The page allows being shown on its own site, which is camwall's."
            return False, NOT_EMBEDDABLE + " (X-Frame-Options: SAMEORIGIN)"
        return None, f"The page sends an unusual X-Frame-Options header ({first[:40]}); it may not show."
    return True, "The page can be shown inside camwall."


def check(url, origin_url, self_hosts=(), timeout=TIMEOUT):
    """origin_url: camwall's own address as the wall screen sees it (scheme://host:port)."""
    out = {"reachable": False, "embeddable": None, "reason": "", "warnings": [], "status": None, "final_url": None}
    if not isinstance(url, str) or not url.strip():
        out["reason"] = "No idle page address."
        return out
    url = url.strip()
    origin = _origin_of(origin_url)
    try:
        target = _origin_of(url)
    except ValueError:
        out["reason"] = "This is not a valid web address."
        return out
    if target[0] not in ("http", "https") or not target[1]:
        out["reason"] = "Only http:// and https:// addresses can be shown."
        return out
    if target[1] in {h.lower() for h in self_hosts} and target[2] == origin[2]:
        out["warnings"].append("This address points at camwall itself, not at an idle page such as Immich Kiosk.")
    if origin[0] == "https" and target[0] == "http":
        out["warnings"].append("Camwall is opened over https but this page is http: browsers block such mixed "
                               "content, so the wall would be blank. Use an https address for the idle page.")
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        p = urllib.parse.urlsplit(current)
        scheme = p.scheme.lower()
        if scheme not in ("http", "https"):
            out["reason"] = "The page redirects to a non-web address."
            return out
        path = (p.path or "/") + (("?" + p.query) if p.query else "")
        try:
            if scheme == "https":
                ctx = ssl.create_default_context()
                ctx.check_hostname = False          # LAN pages often use self-signed certificates
                ctx.verify_mode = ssl.CERT_NONE
                conn = http.client.HTTPSConnection(p.hostname, p.port or 443, timeout=timeout, context=ctx)
            else:
                conn = http.client.HTTPConnection(p.hostname, p.port or 80, timeout=timeout)
            try:
                conn.request("GET", path, headers={"User-Agent": UA, "Accept": "text/html,*/*"})
                res = conn.getresponse()
                status, headers = res.status, res.getheaders()
            finally:
                conn.close()                        # headers only: the body is never read
        except (socket.timeout, TimeoutError):
            out["reason"] = f"No answer within {int(timeout)} s: check the address, and that the idle page runs."
            return out
        except (OSError, http.client.HTTPException, ValueError) as e:
            if isinstance(e, ConnectionRefusedError):
                why = "nothing answers at that address and port"
            elif isinstance(e, socket.gaierror):
                why = "the host name is unknown"
            elif isinstance(e, ssl.SSLError):
                why = "the https connection failed"
            else:
                why = type(e).__name__
            out["reason"] = f"Cannot reach the page ({why}): check the address, and that the idle page runs."
            return out
        out["status"], out["final_url"] = status, current
        if status in (301, 302, 303, 307, 308):
            loc = next((v for k, v in headers if k.lower() == "location"), "")
            if not loc:
                break
            current = urllib.parse.urljoin(current, loc)
            continue
        break
    else:
        out["reason"] = "The page redirects too often."
        return out
    out["reachable"] = True
    if out["status"] and out["status"] >= 400:
        out["reason"] = f"The page answers with an error ({out['status']}); the wall would show that error."
        out["embeddable"] = None
        return out
    emb, reason = frame_verdict(headers, origin, _origin_of(out["final_url"]))
    if origin[0] == "https" and _origin_of(out["final_url"])[0] == "http":
        emb = False                                 # the browser blocks it whatever the headers say
        reason = "The page is http while camwall is opened over https; browsers block it (mixed content)."
    out["embeddable"], out["reason"] = emb, reason
    return out

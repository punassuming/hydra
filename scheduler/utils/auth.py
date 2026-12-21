import hashlib
import hmac
import os

from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from ..mongo_client import get_db
from ..redis_client import get_redis
from .logging import setup_logging
from .scoped_principals import authorize, identify_scoped_principal

ADMIN_TOKEN = os.getenv("ADMIN_TOKEN")
ADMIN_DOMAIN = os.getenv("ADMIN_DOMAIN", "admin")

logger = setup_logging(__name__)


def _is_allowed_path(path: str) -> bool:
    return path in {"/health", "/health/orchestration"}


def _is_metrics_path(path: str) -> bool:
    return path == "/metrics" or path.startswith("/metrics/")


def _metrics_access(token: str | None) -> bool:
    """Prometheus and KEDA read /metrics with HYDRA_METRICS_TOKEN (or the admin token); HYDRA_METRICS_PUBLIC opens it."""
    if os.getenv("HYDRA_METRICS_PUBLIC", "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    expected = os.getenv("HYDRA_METRICS_TOKEN", "").strip()
    return bool(expected and token and hmac.compare_digest(token.encode(), expected.encode()))


# The header a login proxy in front of Hydra (oauth2-proxy, see docs/login-proxy.md) sets to the signed-in user.
# Only read when configured, and only as a label for the audit trail: it grants nothing, since requests still need
# a token. Never point it at a header that clients can set directly.
def _user_header() -> str:
    return os.getenv("HYDRA_TRUSTED_USER_HEADER", "").strip()


def _request_user_from_header(request: Request) -> str | None:
    header = _user_header()
    if not header:
        return None
    values = request.headers.getlist(header)
    if len(values) != 1:
        return None
    # This is an audit label (not an auth credential). Do not record injected,
    # combined or control-character-bearing values as if a proxy had vouched for them.
    value = values[0].strip()
    if not value or len(value) > 256 or "," in value or not value.isprintable():
        return None
    return value


def request_user(request: Request) -> str | None:
    """The signed-in user the login proxy named for this request, if any."""
    return getattr(request.state, "user", None)


def _audit_change(request: Request) -> None:
    """One log line per state-changing API call (POST, PUT, PATCH, DELETE), naming who made it."""
    if request.method.upper() in ("GET", "HEAD", "OPTIONS"):
        return
    logger.info(
        "audit method=%s path=%s domain=%s admin=%s user=%s",
        request.method.upper(),
        request.url.path,
        getattr(request.state, "domain", "-"),
        bool(getattr(request.state, "is_admin", False)),
        request_user(request) or "-",
    )


def _extract_token(request: Request) -> str | None:
    header = (request.headers.get("x-api-key") or "").strip()
    if header:
        return header
    scheme, _, credentials = request.headers.get("authorization", "").partition(" ")
    return (credentials.strip() or None) if scheme.lower() == "bearer" else None


def _extract_domain(request: Request) -> str | None:
    header_domain = (request.headers.get("x-domain") or "").strip()
    if header_domain:
        return header_domain
    query_domain = (request.query_params.get("domain") or "").strip()
    if query_domain:
        return query_domain
    return None


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def get_domain_token_hash(domain: str) -> str | None:
    r = get_redis()
    cached = r.get(f"token_hash:{domain}")
    if cached:
        return cached
    db = get_db()
    doc = db.domains.find_one({"domain": domain})
    if doc:
        token_hash = doc.get("token_hash")
        if token_hash:
            r.set(f"token_hash:{domain}", token_hash)
            r.set(f"token_hash:{token_hash}:domain", domain)
            return token_hash
    return None


def _validate_domain_token(domain: str, token: str) -> str | None:
    expected_hash = get_domain_token_hash(domain)
    if not expected_hash:
        return None
    provided_hash = _hash_token(token)
    if hmac.compare_digest(expected_hash, provided_hash):
        return provided_hash
    return None


def _unauthorized_response(detail: str = "unauthorized") -> JSONResponse:
    return JSONResponse(status_code=401, content={"detail": detail})


async def enforce_api_key(request: Request, call_next):
    # Allow CORS preflight without auth
    if request.method.upper() == "OPTIONS":
        return await call_next(request)

    token = _extract_token(request)
    req_domain = _extract_domain(request)
    admin_token = ADMIN_TOKEN or os.getenv("ADMIN_TOKEN")
    request.state.user = _request_user_from_header(request)

    principal = identify_scoped_principal(token) if token else None
    if principal is not None and not _is_allowed_path(request.url.path):
        header_domains = request.headers.getlist("x-domain")
        query_domains = request.query_params.getlist("domain")
        conflicting_domain = len(header_domains) > 1 or len(query_domains) > 1 or any(
            value.strip() != principal.domain for value in header_domains + query_domains
        )
        if conflicting_domain or not authorize(principal, request.method, request.url.path, req_domain):
            logger.warning(
                "audit scoped_access_denied principal=%s domain=%s role=%s method=%s",
                principal.name, principal.domain, principal.role, request.method,
            )
            return JSONResponse(status_code=403, content={"detail": "not permitted for scoped credential"})
        request.state.domain = principal.domain
        request.state.is_admin = False
        request.state.scoped_principal = principal
        request.state.user = f"principal:{principal.name}"
        logger.info(
            "audit scoped_access principal=%s domain=%s role=%s method=%s path=%s",
            principal.name, principal.domain, principal.role, request.method, request.url.path,
        )
        return await call_next(request)

    # Admin token short-circuit (respect ?domain override for observation)
    if admin_token and hmac.compare_digest((token or "").encode(), admin_token.encode()):
        # Audit trail: cross-domain overrides and every state-changing admin
        # call. Routine admin reads (UI polling) stay silent to avoid log spam.
        method = request.method.upper()
        if req_domain and method in ("GET", "HEAD"):
            logger.info(
                "admin token used method=%s domain=%s path=%s user=%s",
                method,
                req_domain,
                request.url.path,
                request.state.user or "-",
            )
        request.state.domain = req_domain or ADMIN_DOMAIN
        request.state.is_admin = True
        _audit_change(request)
        return await call_next(request)

    if _is_allowed_path(request.url.path):
        return await call_next(request)

    if _is_metrics_path(request.url.path):
        if not _metrics_access(token):
            return _unauthorized_response()
        request.state.domain = req_domain or ADMIN_DOMAIN
        request.state.is_admin = False
        request.state.is_metrics = True
        return await call_next(request)

    if not token:
        return _unauthorized_response()

    if not req_domain:
        return _unauthorized_response("domain required")

    token_hash = await run_in_threadpool(_validate_domain_token, req_domain, token)
    if not token_hash:
        return _unauthorized_response()

    request.state.domain = req_domain
    request.state.is_admin = False
    request.state.token_hash = token_hash
    _audit_change(request)
    return await call_next(request)

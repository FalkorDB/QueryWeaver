"""Authentication routes for the text2sql API."""
# pylint: disable=all

import asyncio
import hashlib
import hmac
import logging
import os
import re

from pathlib import Path
from typing import Optional
from urllib.parse import urljoin

from authlib.integrations.starlette_client import OAuth

from fastapi import APIRouter, Request, HTTPException, status
from fastapi.responses import RedirectResponse, HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from jinja2 import Environment, FileSystemLoader, FileSystemBytecodeCache, select_autoescape
from starlette.config import Config
from pydantic import BaseModel

from api.auth.browser_session import (
    clear_browser_session,
    establish_browser_session,
    forget_signup_ticket,
    is_provisioned,
    mark_provisioned,
    read_browser_session,
    read_signup_ticket,
    remember_signup_ticket,
)
from api.auth.email_verification import (
    RESULT_OK,
    PendingSignup,
    code_ttl_seconds,
    consume_pending_signup,
    discard_pending_signup,
    refresh_pending_signup,
    resend_interval_seconds,
    restore_pending_signup,
    restored_code_expired,
    revert_verification_send,
    send_verification_code,
    start_pending_signup,
)
from api.auth.user_management import delete_user_token, ensure_user_in_organizations, validate_user
from api.config import ORGANIZATIONS_GRAPH
from api.core.errors import AuthBackendUnavailableError, TRANSIENT_BACKEND_ERRORS
from api.extensions import db

# Import GENERAL_PREFIX from graphs route
GENERAL_PREFIX = os.getenv("GENERAL_PREFIX")

# Keeps /auth-status responsive while FalkorDB is down: the repair is
# best-effort and retried on the next poll.
PROVISIONING_RETRY_TIMEOUT_SECONDS = 2.0

# How long a login waits for the Organizations-graph write before establishing
# the session without it. A FalkorDB that refuses connections fails fast on its
# own; this covers one that accepts them and then never answers, which would
# otherwise hold the login redirect open indefinitely. Longer than the retry
# bound because a first login creates the user, not just repairs it.
LOGIN_PROVISIONING_TIMEOUT_SECONDS = 5.0

# Router
auth_router = APIRouter(tags=["Authentication"])
TEMPLATES_DIR = str((Path(__file__).resolve().parents[1] / "../app/templates").resolve())

TEMPLATES_CACHE_DIR = "/tmp/jinja_cache"
os.makedirs(TEMPLATES_CACHE_DIR, exist_ok=True)  # ✅ ensures the folder exists

templates = Jinja2Templates(
    env=Environment(
        loader=FileSystemLoader(TEMPLATES_DIR),
        bytecode_cache=FileSystemBytecodeCache(
            directory=TEMPLATES_CACHE_DIR,
            pattern="%s.cache"
        ),
        auto_reload=True,
        autoescape=select_autoescape(['html', 'xml', 'j2'])
    )
)

templates.env.globals["google_tag_manager_id"] = os.getenv("GOOGLE_TAG_MANAGER_ID")

GOOGLE_AUTH = bool(os.getenv("GOOGLE_CLIENT_ID") and os.getenv("GOOGLE_CLIENT_SECRET"))
GITHUB_AUTH = bool(os.getenv("GITHUB_CLIENT_ID") and os.getenv("GITHUB_CLIENT_SECRET"))
EMAIL_AUTH = bool(os.getenv("EMAIL_AUTH_ENABLED", "").lower() in ["true", "1", "yes", "on"])

# ---- Authentication Configuration Helpers ----
def _is_email_auth_enabled() -> bool:
    """Check if email authentication is enabled via environment variable."""
    return EMAIL_AUTH or not (GOOGLE_AUTH or GITHUB_AUTH)

def _is_google_auth_enabled() -> bool:
    """Check if Google OAuth is enabled via environment variables."""
    return GOOGLE_AUTH

def _is_github_auth_enabled() -> bool:
    """Check if GitHub OAuth is enabled via environment variables."""
    return GITHUB_AUTH

def _get_auth_config() -> dict:
    """Get authentication configuration for templates."""
    return {
        "email_auth_enabled": _is_email_auth_enabled(),
        "google_auth_enabled": _is_google_auth_enabled(),
        "github_auth_enabled": _is_github_auth_enabled(),
    }

# Data models for email authentication
class EmailLoginRequest(BaseModel):
    """_summary_

    Args:
        BaseModel (_type_): _description_
    """
    email: str
    password: str

class EmailSignupRequest(BaseModel):
    """_summary_

    Args:
        BaseModel (_type_): _description_
    """
    firstName: str
    lastName: str
    email: str
    password: str

class EmailResendRequest(BaseModel):
    """Request to re-send a signup verification code."""
    email: str

class EmailVerifyRequest(BaseModel):
    """The confirmation code, typed back in by the browser that signed up."""
    email: str
    code: str

# ---- Password utilities ----
def _hash_password(password: str) -> str:
    """Hash a password using PBKDF2 with a random salt."""
    salt = os.urandom(32)
    password_hash = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, 100000)
    return (salt + password_hash).hex()

def _verify_password(password: str, stored_password_hex: str) -> bool:
    """Verify a password against its hash using constant-time comparison."""
    try:
        stored_password = bytes.fromhex(stored_password_hex)
        salt = stored_password[:32]
        stored_hash = stored_password[32:]

        password_hash = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), salt, 100000)

        return hmac.compare_digest(password_hash, stored_hash)
    except (ValueError, TypeError):
        return False

def _sanitize_for_log(value: str) -> str:
    """Sanitize user input for logging by removing newlines and carriage returns."""
    if not isinstance(value, str):
        try:
            value = str(value)
        except Exception:  # pylint: disable=broad-exception-caught
            # Defensive: a custom __str__ may raise. Log sanitisation must never
            # be fatal to the auth flow, so fall back to a safe placeholder.
            return '<unprintable>'
    # Strip carriage returns first, then newlines. The final ``.replace('\n', '')``
    # must be the outermost (returned) call so that CodeQL's log-injection sanitizer
    # (ReplaceLineBreaksSanitizer, which only recognises a first argument of "\n" or
    # "\r\n") treats the returned value as sanitised.
    return value.replace('\r', '').replace('\n', '')

def _validate_email(email: str) -> bool:
    """Basic email validation."""
    # ``\Z`` rather than ``$``: ``$`` also matches immediately before a trailing
    # newline, which would let "victim@example.com\nBcc: ..." through and split
    # the headers of the verification mail this address is about to receive.
    pattern = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\Z'
    return re.match(pattern, email) is not None

async def _email_account_exists(email: str) -> bool:
    """Return True if an account already exists for the given email (any provider).

    Exceptions are intentionally not swallowed so callers fail closed (treat the
    account as existing / abort the signup) rather than issuing a session token.
    """
    organizations_graph = db.select_graph(ORGANIZATIONS_GRAPH)
    # Use a UNION of two label-scoped lookups so each side hits the (label, email)
    # index and short-circuits with LIMIT 1. This avoids both a full-graph scan and
    # the Cartesian product that two chained OPTIONAL MATCH clauses would produce.
    query = """
    MATCH (u:User {email: $email}) RETURN u AS account_node LIMIT 1
    UNION
    MATCH (i:Identity {email: $email}) RETURN i AS account_node LIMIT 1
    """
    result = await organizations_graph.query(query, {"email": email})
    return bool(result.result_set)

async def _authenticate_email_user(email: str, password: str):
    """Authenticate an email user."""
    try:
        organizations_graph = db.select_graph(ORGANIZATIONS_GRAPH)

        # Find user by email
        query = """
        MATCH (i:Identity {provider: 'email', email: $email})-[:AUTHENTICATES]->(u:User)
        RETURN i, u
        """

        result = await organizations_graph.query(query, {"email": email})

        if not result.result_set:
            return False, "Invalid email or password"

        identity = result.result_set[0][0]
        user = result.result_set[0][1]

        # Verify password - access Node properties correctly
        stored_password_hash = identity.properties.get('password_hash')
        if not stored_password_hash or not _verify_password(password, stored_password_hash):
            return False, "Invalid email or password"

        # Update last login
        update_query = """
        MATCH (i:Identity {provider: 'email', email: $email})
        SET i.last_login = timestamp()
        """
        await organizations_graph.query(update_query, {"email": email})

        logging.info("EMAIL USER AUTHENTICATED: email=%r", _sanitize_for_log(email))
        return True, {"identity": identity, "user": user}

    except TRANSIENT_BACKEND_ERRORS as e:
        logging.error("Auth store unreachable while authenticating email user: %s", e)
        # Not "wrong password" — we never got to check. Surfaced separately so the
        # caller can answer 503 instead of accusing the user of bad credentials.
        raise AuthBackendUnavailableError(str(e)) from e


async def _complete_login(request: Request, provider: str, user_data: dict) -> None:
    """Finish a successful login by establishing the browser session.

    Order matters: the signed session cookie *is* the browser's credential, so it
    is established regardless of whether the Organizations-graph write lands. A
    FalkorDB outage during login therefore costs the user their stored profile
    (retried later from ``/auth-status``), not their ability to log in. The write
    is bounded by ``LOGIN_PROVISIONING_TIMEOUT_SECONDS``, so that holds for a
    FalkorDB that hangs as well as for one that refuses connections.

    No API token is minted here. The browser never receives one — storing a
    bearer credential in a cookie put it on disk in clear text for the whole of
    its lifetime — so a token minted at login would be an orphan `Token` node
    that nothing can present and logout cannot revoke. `ensure_user_in_organizations`
    accepts `api_token=None` and persists the User/Identity records without one;
    programmatic clients mint theirs on demand from the tokens API.
    """
    email = user_data.get("email")
    if not email:
        # Every identity in the system is keyed by email; without one there is
        # nothing to log the user in as. Fail loudly instead of half-succeeding.
        logging.warning("No email address available from %s", provider)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"No email address available from {provider}",
        )

    handler = getattr(request.app.state, "callback_handler", None)
    if handler is None:
        logging.error("OAuth callback handler not registered in app state")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Authentication handler not configured",
        )

    try:
        provisioned = bool(await asyncio.wait_for(
            handler(provider, user_data, None),
            timeout=LOGIN_PROVISIONING_TIMEOUT_SECONDS,
        ))
    except asyncio.TimeoutError:
        logging.warning("The user store did not answer during the %s login", provider)
        provisioned = False
    if not provisioned:
        logging.warning(
            "Logged in via %s from the session cookie alone; the user store write did not land",
            provider,
        )

    if not establish_browser_session(
        request,
        email=email,
        name=user_data.get("name"),
        picture=user_data.get("picture"),
        provider=provider,
        provider_user_id=user_data.get("id"),
        provisioned=provisioned,
    ):
        # The session cookie is the only browser credential now, so a failure
        # here means the redirect would land the user back on a logged-out page
        # with no way to tell why. Fail the login instead.
        logging.error("Could not establish a browser session for the %s login", provider)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Could not establish a login session",
        )


def _signup_accepted(email: str) -> JSONResponse:
    """The one answer ``/signup/email`` gives once the form itself is valid.

    202, not 201: the account does not exist yet, and will not until the code
    comes back. It reads the same whether a code went out or the address was
    refused one for being asked too often -- a 429 here would say that a signup
    for this address is already in flight, which is the same question
    ``/signup/email/resend`` deliberately refuses to answer.
    """
    return JSONResponse({
        "success": True,
        "pending": True,
        "email": email,
        "message": "Check your inbox for the confirmation code.",
        "codeTtlSeconds": code_ttl_seconds(),
        # So the resend button comes back exactly when another request
        # would be honoured, whatever the deployment configured.
        "retryAfterSeconds": resend_interval_seconds(),
    }, status_code=status.HTTP_202_ACCEPTED)


# ---- Email Authentication Routes ----
@auth_router.post("/signup/email")
async def email_signup(request: Request, signup_data: EmailSignupRequest) -> JSONResponse:
    """Handle email/password user registration."""
    try:
        # Check if email authentication is enabled
        if not _is_email_auth_enabled():
            return JSONResponse(
                {"success": False, "error": "Email authentication is not enabled"},
                status_code=status.HTTP_403_FORBIDDEN
            )

        # Validate required fields
        if not all([signup_data.firstName, signup_data.lastName,
                    signup_data.email, signup_data.password]):
            return JSONResponse(
                {"success": False, "error": "All fields are required"},
                status_code=status.HTTP_400_BAD_REQUEST
            )

        first_name = signup_data.firstName.strip()
        last_name = signup_data.lastName.strip()
        email = signup_data.email.strip().lower()
        password = signup_data.password

        # Validate email format
        if not _validate_email(email):
            return JSONResponse(
                {"success": False, "error": "Invalid email format"},
                status_code=status.HTTP_400_BAD_REQUEST
            )

        # Validate password strength
        if len(password) < 8:
            return JSONResponse(
                {"success": False, "error": "Password must be at least 8 characters long"},
                status_code=status.HTTP_400_BAD_REQUEST
            )

        # Reject signup when an account already exists for this email (under ANY
        # provider). Issuing a session token for an existing account here would let
        # an attacker take over that account without knowing its password
        # (CVE-2026-10130, authentication bypass via signup token issuance).
        if await _email_account_exists(email):
            logging.info("Signup attempt for existing account: %s", _sanitize_for_log(email))
            # An account exists, so any code still outstanding for this address
            # must not stay redeemable against it.
            await discard_pending_signup(email)
            return JSONResponse(
                {"success": False, "error": "An account with this email already exists"},
                status_code=status.HTTP_409_CONFLICT
            )

        # Nothing is created yet. The details are parked on a PendingSignup node
        # and only become a User when the mailed code is typed back in, so an
        # address the registrant does not control never turns into an account.
        password_hash = _hash_password(password)
        issue = await start_pending_signup(email, first_name, last_name, password_hash)

        if not issue.issued:
            # Refused for asking too often. Answered exactly like a success so
            # the state of a stranger's signup stays private; the caller can
            # still use the code they were sent a moment ago.
            logging.info("Verification code not issued for %s", _sanitize_for_log(email))
            return _signup_accepted(email)

        if not await send_verification_code(email, first_name, issue.code):
            if issue.displaced:
                # This address already had a record before the failed send: a
                # live code the user may be holding, or the send counters of a
                # voided signup. Put it back rather than deleting it, which
                # would lose the code or reset the send limit.
                await revert_verification_send(email, issue)
            else:
                # Nothing was displaced, so the record is dead weight that would
                # only burn the rate limit on the retry.
                await discard_pending_signup(email)
            logging.error("Could not send the verification email for %s",
                          _sanitize_for_log(email))
            return JSONResponse(
                {"success": False,
                 "error": "Could not send the verification email - please retry"},
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE
            )

        # The other half of the code. It stays in this browser's session, so the
        # code is only redeemable here -- someone else re-submitting this
        # address cannot have their password confirmed by its owner.
        remember_signup_ticket(request, email=email, ticket=issue.ticket)

        logging.info("Verification code sent for pending signup: %s",
                     _sanitize_for_log(email))

        return _signup_accepted(email)

    except (AuthBackendUnavailableError, *TRANSIENT_BACKEND_ERRORS) as e:
        # Same reasoning as /login/email: an unreachable store is not a rejected
        # registration, and answering 500 tells the caller to give up on
        # something a retry would fix.
        logging.error("Auth store unreachable during signup: %s", e)
        return JSONResponse(
            {"success": False,
             "error": "Authentication service temporarily unavailable - please retry"},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE
        )
    except Exception as e:
        logging.error("Signup error: %s", e)
        return JSONResponse(
            {"success": False, "error": "Registration failed"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR
        )

def _code_refused() -> JSONResponse:
    """The one answer every refused verification code gets.

    It has to work for every reason a code is refused, because it must not say
    which one it was. That includes a signup voided by running out of guesses,
    which a resend cannot revive -- only signing up again does -- so the way
    out it offers covers both.
    """
    return JSONResponse(
        {"success": False,
         "error": "That code is not valid or has expired. "
                  "Request a new code, or sign up again if none arrives."},
        status_code=status.HTTP_400_BAD_REQUEST
    )


async def _recover_signup(
    request: Request, pending: PendingSignup
) -> Optional[JSONResponse]:
    """Put back a redeemed signup whose account was not created.

    Returns the answer to give when retrying the same code cannot work -- the
    record could not be put back, or its code expired while the write failed --
    and ``None`` when it can, leaving the caller to say so.
    """
    if not await restore_pending_signup(pending):
        return _restart_signup(request, pending.email)
    if restored_code_expired(pending):
        # Back in place with its ticket, so a resend from this browser works.
        return _code_refused()
    return None


def _restart_signup(request: Request, email: str) -> JSONResponse:
    """Answer a redeemed code whose signup could be neither finished nor put back.

    The pending record is gone and the store would not take it back, so the code
    is spent for good and "please retry" would be a promise nothing can keep.
    Say so, and flag it so the page leaves the code screen for the signup form.
    """
    forget_signup_ticket(request)
    logging.error("Could not restore the pending signup for %s after a failure",
                  _sanitize_for_log(email))
    return JSONResponse(
        {"success": False,
         "restart_signup": True,
         "error": "We could not finish creating your account. "
                  "Please sign up again."},
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE
    )


@auth_router.post("/signup/email/verify")
async def verify_email(request: Request, verify_data: EmailVerifyRequest) -> JSONResponse:
    """Redeem a signup confirmation code.

    This is where the account is actually created. Producing the code is the
    proof that the registrant controls the address, so creating the ``User``
    here -- rather than at signup and flagging it afterwards -- is what keeps an
    unconfirmed address from existing as an account at all.

    A code rather than a link because the code has to come back to the session
    that submitted the form. Mail a link instead and anyone can be signed up by
    a stranger who picked their password: the victim's click would be enough to
    create the account, and the stranger would know the password to it. The
    person who fills in the form is the only one who sees both halves.

    Both halves are checked. The ticket held in this browser's session is the
    other one, and without it the same attack survives the change to codes:
    re-submit a stranger's pending signup with a password of your own, and the
    code that reaches them redeems *your* password. A code is only good in the
    browser it was issued to.

    Every refusal reads the same. Whether the address has a signup pending, a
    wrong code, an expired one or nothing at all is not something an
    unauthenticated caller gets to learn by guessing.
    """
    if not _is_email_auth_enabled():
        return JSONResponse(
            {"success": False, "error": "Email authentication is not enabled"},
            status_code=status.HTTP_403_FORBIDDEN
        )

    email = verify_data.email.strip().lower() if verify_data.email else ""
    code = verify_data.code.strip() if verify_data.code else ""

    rejected = _code_refused()

    if not _validate_email(email) or not code:
        return rejected

    ticket = read_signup_ticket(request, email=email)
    if not ticket:
        # No signup was started in this browser for this address, so there is
        # nothing here to confirm -- whatever code the caller has, it belongs to
        # somebody else's session.
        logging.info("Verification without a signup ticket for %s",
                     _sanitize_for_log(email))
        return rejected

    try:
        pending, result = await consume_pending_signup(email, code, ticket)
        if result != RESULT_OK or pending is None:
            logging.info("Verification refused for %s: %s",
                         _sanitize_for_log(email), result)
            return rejected

        # Redeeming deleted the pending signup before the account exists. Until
        # the account write lands, any failure puts the record back and keeps
        # the ticket, so the retry the user is told to make can still succeed.
        try:
            # The address may have acquired an account by another route (Google,
            # GitHub) while the code sat unused.
            account_exists = await _email_account_exists(pending.email)
            created = False
            if not account_exists:
                # ``api_token=None``: the browser is credentialed by the session
                # cookie, so minting a token here would only leave an orphan Token
                # node. The password goes in with the identity: a second write
                # could fail and leave an account that cannot be logged into and
                # cannot be signed up for again.
                is_new_identity, user_info = await ensure_user_in_organizations(
                    pending.email, pending.email, pending.full_name, "email", None,
                    password_hash=pending.password_hash,
                )
                created = bool(
                    is_new_identity and user_info and user_info.get("new_identity")
                )
        except Exception:
            recovery = await _recover_signup(request, pending)
            if recovery is not None:
                return recovery
            raise

        if not account_exists and not created:
            logging.error("Could not create the verified account for %s",
                          _sanitize_for_log(pending.email))
            recovery = await _recover_signup(request, pending)
            if recovery is not None:
                return recovery
            return JSONResponse(
                {"success": False,
                 "error": "Could not create your account. Please try again."},
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        # The code is spent from here on, so the ticket that went with it has
        # nothing left to unlock.
        forget_signup_ticket(request)

        if account_exists:
            # The code is spent either way: it must not log anyone into an
            # account somebody else created for the address.
            logging.info("Verification code for an address that now has an account: %s",
                         _sanitize_for_log(pending.email))
            return JSONResponse(
                {"success": False,
                 "error": "This address already has an account. Sign in instead."},
                status_code=status.HTTP_409_CONFLICT
            )

        if not establish_browser_session(
            request,
            email=pending.email,
            name=pending.full_name,
            provider="email",
            provider_user_id=pending.email,
            provisioned=True,
        ):
            # Unlike the old signup path this is recoverable: the account is
            # real, so the user can simply log in.
            logging.error("Verified %s but could not establish a browser session",
                          _sanitize_for_log(pending.email))
            return JSONResponse(
                {"success": False,
                 "error": "Your account is ready, but we could not sign you in. "
                          "Please log in."},
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

        logging.info("Email verified and account created: %s",
                     _sanitize_for_log(pending.email))
        return JSONResponse({
            "success": True,
            "email": pending.email,
            "name": pending.full_name,
        })

    except (AuthBackendUnavailableError, *TRANSIENT_BACKEND_ERRORS) as e:
        logging.error("Auth store unreachable during email verification: %s", e)
        return JSONResponse(
            {"success": False,
             "error": "Authentication service temporarily unavailable - please retry"},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE
        )
    except Exception as e:
        logging.error("Email verification error: %s", e)
        return JSONResponse(
            {"success": False, "error": "Could not confirm your email address"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


@auth_router.post("/signup/email/resend")
async def resend_verification_email(
    request: Request, resend_data: EmailResendRequest
) -> JSONResponse:
    """Re-send a signup verification code.

    Always answers the same way once the address is well-formed. Whether it has
    a signup awaiting confirmation, an account already, or nothing at all is not
    something an unauthenticated caller gets to learn from this endpoint -- and
    that includes the rate-limit state, which would otherwise answer the same
    question a beat later.
    """
    if not _is_email_auth_enabled():
        return JSONResponse(
            {"success": False, "error": "Email authentication is not enabled"},
            status_code=status.HTTP_403_FORBIDDEN
        )

    email = resend_data.email.strip().lower() if resend_data.email else ""
    if not _validate_email(email):
        return JSONResponse(
            {"success": False, "error": "Invalid email format"},
            status_code=status.HTTP_400_BAD_REQUEST
        )

    accepted = JSONResponse(
        {"success": True,
         "message": "If that address is waiting to be confirmed, a new code is on its way.",
         "retryAfterSeconds": resend_interval_seconds()},
        status_code=status.HTTP_202_ACCEPTED
    )

    try:
        issue = await refresh_pending_signup(email)
    except (AuthBackendUnavailableError, *TRANSIENT_BACKEND_ERRORS) as e:
        logging.error("Auth store unreachable during verification resend: %s", e)
        return JSONResponse(
            {"success": False,
             "error": "Authentication service temporarily unavailable - please retry"},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE
        )

    if not issue.issued:
        # Unknown address, throttled and exhausted are indistinguishable here by
        # design, and are not told apart anywhere else either: knowing which one
        # it was is the answer this endpoint exists to withhold.
        logging.info("Verification resend not issued for %s", _sanitize_for_log(email))
        return accepted

    if not await send_verification_code(email, issue.first_name, issue.code):
        # Nothing left the building, so hand the send back and put the code the
        # user may already be holding back in force.
        await revert_verification_send(email, issue)
        logging.error("Could not re-send the verification email for %s",
                      _sanitize_for_log(email))

    return accepted


@auth_router.post("/login/email")
async def email_login(request: Request, login_data: EmailLoginRequest) -> JSONResponse:
    """Handle email/password user login."""
    try:
        # Check if email authentication is enabled
        if not _is_email_auth_enabled():
            return JSONResponse(
                {"success": False, "error": "Email authentication is not enabled"},
                status_code=status.HTTP_403_FORBIDDEN
            )

        # Validate required fields
        if not login_data.email or not login_data.password:
            return JSONResponse(
                {"success": False, "error": "Email and password are required"},
                status_code=status.HTTP_400_BAD_REQUEST
            )

        email = login_data.email.strip().lower()
        password = login_data.password

        # Validate email format
        if not _validate_email(email):
            return JSONResponse(
                {"success": False, "error": "Invalid email format"},
                status_code=status.HTTP_400_BAD_REQUEST
            )

        # Authenticate user
        try:
            success, result = await _authenticate_email_user(email, password)
        except AuthBackendUnavailableError:
            return JSONResponse(
                {"success": False,
                 "error": "Authentication service temporarily unavailable - please retry"},
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE
            )

        if not success:
            return JSONResponse(
                {"success": False, "error": result},
                status_code=status.HTTP_401_UNAUTHORIZED
            )

        # Set session data - result is a dict when success is True
        if isinstance(result, dict):
            identity_node = result.get("identity")

            identity_props = (
                identity_node.properties
                if identity_node and hasattr(identity_node, "properties")
                else {}
            )

            user_data = {
                'id': identity_props.get("provider_user_id", email),
                'email': identity_props.get('email', email),
                'name': identity_props.get('name', ''),
                'picture': identity_props.get('picture', ''),
            }

            await _complete_login(request, 'email', user_data)
            return JSONResponse({"success": True}, status_code=200)

        return JSONResponse(
            {"success": False, "error": "Authentication failed"},
            status_code=status.HTTP_401_UNAUTHORIZED
        )
    except Exception as e:
        logging.error("Login error: %s", e)
        return JSONResponse(
            {"success": False, "error": "Login failed"},
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR
        )

# ---- Helpers ----
def _get_provider_client(request: Request, provider: str):
    """Get an OAuth provider client from app.state.oauth"""
    oauth = getattr(request.app.state, "oauth", None)
    if not oauth:
        raise HTTPException(status_code=500, detail="OAuth not configured")

    client = getattr(oauth, provider, None)
    if not client:
        raise HTTPException(status_code=500, detail=f"OAuth provider {provider} not configured")
    return client

def _build_callback_url(request: Request, path: str) -> str:
    """Build absolute callback URL, honoring OAUTH_BASE_URL if provided."""
    base_override = os.getenv("OAUTH_BASE_URL")
    base = base_override if base_override else str(request.base_url)
    if not base.endswith("/"):
        base += "/"
    return urljoin(base, path.lstrip("/"))

# ---- Routes ----
@auth_router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def home() -> HTMLResponse:
    """
    Serve the React SPA (Single Page Application).
    The React app handles authentication state via /auth-status endpoint.
    """
    from fastapi.responses import FileResponse
    
    # Serve the React build's index.html
    dist_path = Path(__file__).resolve().parents[1] / "../app/dist"
    index_path = dist_path / "index.html"
    
    if not index_path.exists():
        return HTMLResponse(
            content="""
            <html>
                <head><title>QueryWeaver - Build Required</title></head>
                <body style="font-family: system-ui; padding: 2rem; max-width: 800px; margin: 0 auto;">
                    <h1>🛠️ Frontend Not Built</h1>
                    <p>Please build the React frontend first:</p>
                    <pre style="background: #f5f5f5; padding: 1rem; border-radius: 4px;">cd app && npm run build</pre>
                    <p>Or run in development mode (recommended for development):</p>
                    <pre style="background: #f5f5f5; padding: 1rem; border-radius: 4px;">cd app && npm run dev</pre>
                    <p><small>The dev server will run on <a href="http://localhost:8080">http://localhost:8080</a> with hot reload.</small></p>
                </body>
            </html>
            """,
            status_code=503
        )
    
    return FileResponse(index_path)

@auth_router.get("/login/google", name="google.login", response_class=RedirectResponse)
async def login_google(request: Request) -> RedirectResponse:
    """Initiate Google OAuth login flow.

    Args:
        request (Request): The incoming request.

    Returns:
        RedirectResponse: The redirect response to the Google OAuth endpoint.
    """

    # Check if Google auth is enabled
    if not _is_google_auth_enabled():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Google authentication is not configured"
        )

    google = _get_provider_client(request, "google")
    redirect_uri = _build_callback_url(request, "login/google/authorized")

    # Helpful hint if localhost vs 127.0.0.1 mismatch is likely
    if not os.getenv("OAUTH_BASE_URL") and "127.0.0.1" in str(request.base_url):
        logging.warning(
            "OAUTH_BASE_URL not set and base URL is 127.0.0.1; "
            "if your Google OAuth app uses 'http://localhost:5000', "
            "set OAUTH_BASE_URL=http://localhost:5000 to avoid redirect_uri mismatch."
        )

    return await google.authorize_redirect(request, redirect_uri)


@auth_router.get("/login/google/authorized", response_class=RedirectResponse)
async def google_authorized(request: Request) -> RedirectResponse:
    """
    Handle Google OAuth callback and user authorization.

    Args:
        request (Request): The incoming request.

    Returns:
        RedirectResponse: The redirect response after handling the callback.
    """
    # Check if Google auth is enabled
    if not _is_google_auth_enabled():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Google authentication is not configured"
        )

    try:
        google = _get_provider_client(request, "google")
        token = await google.authorize_access_token(request)
        resp = await google.get("userinfo", token=token)
        if resp.status_code != 200:
            logging.warning("Failed to retrieve user info from Google")
            raise HTTPException(status_code=400, detail="Failed to get user info from Google")

        user_info = resp.json()

        if user_info:
            user_data = {
                'id': user_info.get('id') or user_info.get('sub'),
                'email': user_info.get('email'),
                'name': user_info.get('name'),
                'picture': user_info.get('picture'),
            }

            # Call the registered Google callback handler if it exists to store user data.
            await _complete_login(request, 'google', user_data)

            return RedirectResponse(url="/", status_code=302)

        # If we reach here, user_info was falsy
        logging.warning("No user info received from Google OAuth")
        raise HTTPException(status_code=400, detail="Failed to get user info from Google")

    except HTTPException:
        # _complete_login raises 500s for our own misconfiguration; re-labelling
        # those as a 400 would blame the caller for a server-side fault.
        raise
    except Exception as e:
        logging.error("Google OAuth authentication failed: %s", str(e))  # nosemgrep
        raise HTTPException(status_code=400, detail="Authentication failed") from e


@auth_router.get("/login/google/callback", response_class=RedirectResponse)
async def google_callback_compat(request: Request) -> RedirectResponse:
    """Handle Google OAuth callback redirect for compatibility."""
    qs = f"?{request.url.query}" if request.url.query else ""
    redirect = f"/login/google/authorized{qs}"
    return RedirectResponse(url=redirect, status_code=status.HTTP_307_TEMPORARY_REDIRECT)


@auth_router.get("/login/github",  name="github.login", response_class=RedirectResponse)
async def login_github(request: Request) -> RedirectResponse:
    """Handle GitHub OAuth login redirect."""
    # Check if GitHub auth is enabled
    if not _is_github_auth_enabled():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, 
            detail="GitHub authentication is not configured"
        )

    github = _get_provider_client(request, "github")
    redirect_uri = _build_callback_url(request, "login/github/authorized")

    # Helpful hint if localhost vs 127.0.0.1 mismatch is likely
    if not os.getenv("OAUTH_BASE_URL") and "127.0.0.1" in str(request.base_url):
        logging.warning(
            "OAUTH_BASE_URL not set and base URL is 127.0.0.1; "
            "if your GitHub OAuth app uses 'http://localhost:5000', "
            "set OAUTH_BASE_URL=http://localhost:5000 to avoid redirect_uri mismatch."
        )

    return await github.authorize_redirect(request, redirect_uri)


@auth_router.get("/login/github/authorized", response_class=RedirectResponse)
async def github_authorized(request: Request) -> RedirectResponse:
    """Handle GitHub OAuth authorization callback."""
    # Check if GitHub auth is enabled
    if not _is_github_auth_enabled():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, 
            detail="GitHub authentication is not configured"
        )
    try:
        github = _get_provider_client(request, "github")
        token = await github.authorize_access_token(request)

        # Fetch GitHub user info
        resp = await github.get("user", token=token)
        if resp.status_code != 200:
            logging.error("Failed to fetch GitHub user info: %s", resp.text)  # nosemgrep
            return RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)

        user_info = resp.json()

        # Get user email if not public
        email = user_info.get("email")
        if not email:
            # Try to get primary email from emails endpoint
            email_resp = await github.get("user/emails", token=token)
            if email_resp.status_code == 200:
                emails = email_resp.json()
                for email_obj in emails:
                    if email_obj.get("primary"):
                        email = email_obj.get("email")
                        break

        if user_info:
            user_data = {
                'id': user_info.get('id'),
                'email': email,
                'name': user_info.get('name'),
                'picture': user_info.get('avatar_url'),
            }

            # Call the registered GitHub callback handler if it exists to store user data.
            await _complete_login(request, 'github', user_data)

            return RedirectResponse(url="/", status_code=302)

        # If we reach here, user_info was falsy
        logging.warning("No user info received from GitHub OAuth")
        raise HTTPException(status_code=400, detail="Failed to get user info from Github")

    except HTTPException:
        # _complete_login raises 500s for our own misconfiguration; re-labelling
        # those as a 400 would blame the caller for a server-side fault.
        raise
    except Exception as e:
        logging.error("GitHub OAuth authentication failed: %s", str(e))  # nosemgrep
        raise HTTPException(status_code=400, detail="Authentication failed") from e


@auth_router.get("/login/github/callback", response_class=RedirectResponse)
async def github_callback_compat(request: Request) -> RedirectResponse:
    """Handle GitHub OAuth callback redirect for compatibility."""
    qs = f"?{request.url.query}" if request.url.query else ""
    redirect = f"/login/github/authorized{qs}"
    return RedirectResponse(url=redirect, status_code=status.HTTP_307_TEMPORARY_REDIRECT)


@auth_router.get("/auth-status")
async def auth_status(request: Request) -> JSONResponse:
    """Check authentication status for the React app.

    Returns:
        JSONResponse: Authentication status with user info if authenticated
    """
    try:
        user_info, is_authenticated = await validate_user(request)
    except AuthBackendUnavailableError:
        # Only reachable for an explicitly supplied API token; a browser login
        # never consults the database.
        return JSONResponse(
            content={"authenticated": False,
                     "error": "Authentication service temporarily unavailable"},
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE
        )

    if is_authenticated and user_info:
        response = JSONResponse(
            content={
                "authenticated": True,
                "providers": _get_auth_config(),
                "user": {
                    # Falls back to the email so the id is always a usable string
                    # for clients, even for database-backed API tokens.
                    "id": str(user_info.get("id") or user_info.get("email")),
                    "email": user_info.get("email"),
                    "name": user_info.get("name"),
                    "picture": user_info.get("picture"),
                    "provider": user_info.get("provider")
                }
            }
        )
        await _retry_pending_provisioning(request)
        return response

    # Not authenticated - return 200 with authenticated: false
    # This is NOT an error - unauthenticated users can still use the app
    return JSONResponse(
        content={"authenticated": False, "providers": _get_auth_config()},
        status_code=200
    )


async def _retry_pending_provisioning(request: Request) -> None:
    """Finish a login whose Organizations-graph write failed at the time.

    Logging in no longer needs FalkorDB, so a user can be signed in without a
    stored ``User``/``Identity`` record. This retries that write on the next
    status poll and is strictly best-effort: it must never change the
    authentication verdict.

    Only the identity records are repaired - no API token is minted here. The
    browser login stands on its own, and a read-only status poll is the wrong
    place to hand out a fresh programmatic credential.

    Bounded by a short timeout: this runs on every status poll for exactly the
    users a continuing outage affects, and they must not wait on the connect
    timeout to see a page.
    """
    if is_provisioned(request):
        return

    session_user = read_browser_session(request)
    if not session_user:
        return

    email = session_user.get("email")
    provider = session_user.get("provider")
    if not email or not provider:
        return

    try:
        _, identity_info = await asyncio.wait_for(
            ensure_user_in_organizations(
                session_user.get("id") or email,
                email,
                session_user.get("name"),
                provider,
                None,
                session_user.get("picture"),
            ),
            timeout=PROVISIONING_RETRY_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        logging.warning("Deferred user provisioning timed out; will retry on the next poll")
        return
    except Exception as e:  # pylint: disable=broad-exception-caught
        logging.warning("Deferred user provisioning failed: %s", e)
        return

    if identity_info is not None:
        mark_provisioned(request)


@auth_router.get("/logout")
@auth_router.post("/logout")
async def logout(request: Request):
    """Handle user logout and delete session cookies.

    Supports both GET and POST methods for backward compatibility:
    - GET: For direct navigation (bookmarks, links, old clients)
    - POST: For programmatic logout from the app
    """
    # The browser session is the primary credential, so it must go first --
    # otherwise deleting the api_token cookie would leave the user logged in.
    clear_browser_session(request)

    # For GET requests, redirect to home page
    if request.method == "GET":
        response = RedirectResponse(url="/", status_code=302)
        api_token = request.cookies.get("api_token")
        if api_token:
            response.delete_cookie("api_token")
            await delete_user_token(api_token)
        return response

    # For POST requests, return JSON
    response = JSONResponse(content={"success": True})
    api_token = request.cookies.get("api_token")
    if api_token:
        response.delete_cookie("api_token")
        await delete_user_token(api_token)
    return response

# ---- Hook for app factory ----
def init_auth(app):
    """Initialize OAuth and sessions for the app."""

    config = Config(environ=os.environ)
    oauth = OAuth(config)

    # Only register Google OAuth if credentials are available
    if _is_google_auth_enabled():
        oauth.register(
            name="google",
            client_id=os.getenv("GOOGLE_CLIENT_ID"),
            client_secret=os.getenv("GOOGLE_CLIENT_SECRET"),
            server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
            api_base_url="https://openidconnect.googleapis.com/v1/",
            client_kwargs={"scope": "openid email profile"},
        )
        logging.info("Google OAuth initialized successfully")
    else:
        logging.info("Google OAuth not configured - skipping registration")

    # Only register GitHub OAuth if credentials are available
    if _is_github_auth_enabled():
        oauth.register(
            name="github",
            client_id=os.getenv("GITHUB_CLIENT_ID"),
            client_secret=os.getenv("GITHUB_CLIENT_SECRET"),
            access_token_url="https://github.com/login/oauth/access_token",
            authorize_url="https://github.com/login/oauth/authorize",
            api_base_url="https://api.github.com/",
            client_kwargs={"scope": "user:email"},
        )
        logging.info("GitHub OAuth initialized successfully")
    else:
        logging.info("GitHub OAuth not configured - skipping registration")

    app.state.oauth = oauth

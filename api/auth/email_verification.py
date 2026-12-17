"""Signup email verification -- the holding pen for accounts that do not exist yet.

Signing up does not create a user. It records the submitted details on a
``PendingSignup`` node and mails a six-digit code; typing that code back into
the browser that signed up is what creates the ``User`` and ``Identity`` and
logs it in. An address that is never confirmed therefore never becomes an
account at all -- nothing to count, nothing to log in as, nothing to clean up
beyond an expiring node.

That ordering is what makes the guarantee cheap. There is no ``email_verified``
flag to check at every call site and no half-real user for the org graph,
analytics or quota logic to trip over, because an unverified address is simply
absent from the account graph.

A code rather than a link, deliberately. A link can be opened by whoever
receives it, which is the wrong person in the case that matters: submit someone
else's address with a password of your choosing, and their click would create an
account they do not control the password to. A code has to be carried back to
the session that submitted the form, and the person who submitted it never sees
the mail. It also means no URL for a mail scanner to fetch and silently burn.

The code alone is not quite enough, because two people can submit the same
address. Whoever writes last owns the stored password, and the code that goes
out is mailed to the address, not to the submitter -- so a stranger could
re-submit someone else's pending signup with a password of their own and let the
owner redeem it for them. Each submission therefore also mints a ticket that
stays in the submitting browser's session, and a code is only redeemable by the
browser holding the ticket that was issued with it. Re-submission then costs the
first submitter their pending signup, which is a nuisance they can undo by
signing up again, rather than an account under someone else's password.

The code is short, so its secrecy cannot rest on entropy -- a million
possibilities is nothing to a script. What bounds it is the attempt limit: a
handful of wrong guesses voids the pending signup, and the code expires in
minutes. Each guess is checked and counted in the same write, so a burst of
concurrent guesses cannot get more than the limit between them. Only the
SHA-256 is stored, which keeps a casual reader of the graph from lifting a live
code, but the attempt limit is the actual defence.

Codes are single-use (consuming one deletes the node) and expiring, and sends
are rate-limited per address so the endpoint cannot be used to mail-bomb a third
party.
"""

import hashlib
import html
import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from typing import Optional, Tuple

from api.config import ORGANIZATIONS_GRAPH
from api.extensions import db
from api.mail import send_mail

# Digits in a verification code. Six is what people expect to retype; the
# attempt limit below is what makes it safe, not the length.
CODE_DIGITS = 6

# Long enough to walk to the other device and back, short enough that a code
# left in an inbox is not still live tomorrow.
DEFAULT_TTL_MINUTES = 15

# Wrong guesses allowed before the pending signup is voided. With six digits
# this is the whole defence against grinding the code, so it is deliberately
# small: five wrong guesses out of a million is not a meaningful head start.
DEFAULT_MAX_ATTEMPTS = 5

# Minimum gap between two sends to one address.
DEFAULT_RESEND_INTERVAL_SECONDS = 60

# Total sends allowed for one pending signup, resend included. Bounds how much
# mail a single submitted address can generate.
DEFAULT_MAX_SENDS = 5

# Outcomes of redeeming a code, kept as constants so routes and tests agree on
# the spelling.
RESULT_OK = "ok"
RESULT_INVALID = "invalid"
RESULT_EXPIRED = "expired"


@dataclass(frozen=True)
class PendingSignup:
    """The details captured at signup, replayed when the code is redeemed."""

    email: str
    first_name: str
    last_name: str
    password_hash: str
    # The record as it stood before it was redeemed, for putting it back if the
    # account then cannot be created. Kept out of repr: it holds the hashes.
    snapshot: Optional[dict] = field(default=None, compare=False, repr=False)

    @property
    def full_name(self) -> str:
        """Display name, matching the format the signup route stored."""
        return f"{self.first_name} {self.last_name}".strip()


@dataclass(frozen=True)
class CodeIssue:
    """The result of asking for a verification code.

    ``code`` is the only time the raw value exists outside the mail, and
    ``ticket`` the only time that value exists outside the caller's session; the
    graph keeps just their hashes. Nothing here says *why* a code was refused:
    the routes answer refusals and successes identically, so the reason would
    only be a way to ask the graph questions about other people's addresses.

    ``previous`` is the record exactly as it stood before this send, so
    ``revert_verification_send`` can put it back if the mail never goes out. It
    is the whole property map rather than the handful of fields that seemed
    interesting: issuing a code rewrites the name, the password hash and the
    ticket as well, and an undo that restores only some of those leaves a
    record nobody submitted -- someone else's code against this caller's
    password. An empty map means the record did not exist until this call.
    """

    code: Optional[str] = None
    first_name: Optional[str] = None
    ticket: Optional[str] = None
    previous: Optional[dict] = None

    @property
    def issued(self) -> bool:
        """Whether a code was actually produced."""
        return self.code is not None

    @property
    def displaced(self) -> bool:
        """Whether this send overwrote a record that is worth putting back.

        That is a record holding a code, or one that has already been sent to:
        a signup voided by running out of guesses keeps no code but does keep
        its send counters, and deleting it on a failed send would hand the next
        submission a fresh send budget at once.
        """
        if not self.previous:
            return False
        return bool(self.previous.get("code_hash") or self.previous.get("send_count"))


def _positive_int_env(name: str, default: int) -> int:
    """Read a positive integer setting, falling back on anything unusable."""
    raw = os.getenv(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if value > 0:
        return value
    logging.warning("Invalid %s value %r, using %s", name, raw, default)
    return default


def code_ttl_seconds() -> int:
    """How long a verification code stays valid."""
    return _positive_int_env("EMAIL_VERIFICATION_TTL_MINUTES", DEFAULT_TTL_MINUTES) * 60


def max_attempts() -> int:
    """Wrong guesses a pending signup survives."""
    return _positive_int_env("EMAIL_VERIFICATION_MAX_ATTEMPTS", DEFAULT_MAX_ATTEMPTS)


def resend_interval_seconds() -> int:
    """Minimum gap between two sends to the same address."""
    return _positive_int_env(
        "EMAIL_VERIFICATION_RESEND_SECONDS", DEFAULT_RESEND_INTERVAL_SECONDS
    )


def max_sends() -> int:
    """Total sends allowed for a single pending signup."""
    return _positive_int_env("EMAIL_VERIFICATION_MAX_SENDS", DEFAULT_MAX_SENDS)


def _now_ms() -> int:
    """Wall-clock milliseconds, matching the units Cypher's ``timestamp()`` uses."""
    return int(time.time() * 1000)


def generate_code() -> str:
    """A fresh zero-padded verification code."""
    return f"{secrets.randbelow(10 ** CODE_DIGITS):0{CODE_DIGITS}d}"


def generate_ticket() -> str:
    """A fresh signup ticket.

    Unlike the code this one is never typed by anybody, so it is as long as it
    wants to be -- and it has to be, because it is the half of the pair that
    never leaves the browser and therefore has no attempt limit behind it.
    """
    return secrets.token_urlsafe(32)


def hash_code(code: str) -> str:
    """Hash a raw code for storage and lookup."""
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def _graph():
    """The Organizations graph, where identity records live."""
    return db.select_graph(ORGANIZATIONS_GRAPH)


# The guard the two issuing queries share. It rides along in the write itself
# rather than being checked first: a single Cypher query is atomic and writes to
# one graph are serialised, so checking separately would let two concurrent
# requests both pass the check and both send while the counter advanced once.
#
# ``stale`` is what keeps the send budget from turning into a permanent lock on
# an address. Nothing deletes a pending signup that is simply never confirmed,
# so without it a stranger could spend an address's five sends, leave the
# counter pinned at its limit for good, and the real owner would never be able
# to sign up. Once the code the counter was rationing has expired the record is
# spent anyway, and the next submission starts a fresh budget on it.
_SEND_GUARD = """
        WITH p, (p.expires_at IS NULL OR p.expires_at < $now) AS stale
        WHERE (stale OR p.send_count < $max_sends)
          AND (p.last_sent_at IS NULL OR $now - p.last_sent_at >= $interval_ms)
"""

# Counts this send, starting over when the record it lands on had expired. The
# interval still applies on that path, so an expired record is not a way to send
# faster -- only a way to keep sending at all.
_COUNT_SEND = "p.send_count = CASE WHEN stale THEN 1 ELSE p.send_count + 1 END"

# Creates the pending signup if it is new, then replaces its details and issues
# a code -- but only for a node the guard lets through. A node created by this
# very query has no code and no expiry, so it counts as stale and always passes.
#
# Each signup it issues also takes the next ``generation`` from one shared
# counter, which is what ``_RESTORE_SIGNUP`` orders by. It is drawn inside the
# write, and FalkorDB applies writes one at a time, so the order is exactly the
# order signups were issued in: no clock, no request that sampled the time and
# then waited, and no two signups sharing a value. The counter is a single node
# holding a number, not a record per address -- nothing about who signed up
# outlives the pending signup itself.
_START_SIGNUP = (
    """
        MERGE (p:PendingSignup {email: $email})
        ON CREATE SET p.created_at = $now, p.send_count = 0
"""
    + _SEND_GUARD
    + """
        WITH p, stale, properties(p) AS previous
        MERGE (sequence:PendingSignupSequence {name: 'signup'})
        SET sequence.value = coalesce(sequence.value, 0) + 1
        SET p.generation = sequence.value,
            p.code_hash = $code_hash,
            p.ticket_hash = $ticket_hash,
            p.first_name = $first_name,
            p.last_name = $last_name,
            p.password_hash = $password_hash,
            p.expires_at = $expires_at,
            p.attempts = 0,
            p.last_sent_at = $now,
            """
    + _COUNT_SEND
    + """
        RETURN previous
"""
)

# Refresh only: never MERGE, so the resend endpoint cannot conjure a pending
# signup for an address nobody submitted. The ticket is deliberately left alone
# -- a resend is another copy of the same signup, not a new one, and rotating it
# would lock out the browser that is waiting for the code.
#
# A record whose guesses ran out has no ticket left (see ``_REDEEM_CODE``) and
# is not refreshed: it is only kept for its send counters, and a code mailed for
# it could never be redeemed. Signing up again is what revives it.
_REFRESH_SIGNUP = (
    """
        MATCH (p:PendingSignup {email: $email})
        WHERE p.ticket_hash IS NOT NULL
"""
    + _SEND_GUARD
    + """
        WITH p, stale, properties(p) AS previous
        SET p.code_hash = $code_hash,
            p.expires_at = $expires_at,
            p.attempts = 0,
            p.last_sent_at = $now,
            """
    + _COUNT_SEND
    + """
        RETURN p.first_name AS first_name, previous
"""
)

# Undoes one send, by putting the record back exactly as it was rather than
# by naming the fields to restore -- ``SET p = $previous`` also drops properties
# the send added, and cannot fall behind a change to what issuing a code writes.
# ``last_sent_at`` is then pushed back to now: the send budget is refunded with
# the rest of the snapshot, but retries still stay one per interval, which is
# what stops a broken transport from being hammered. Matching on the hash this
# send wrote makes the whole thing a no-op if another request has since issued a
# code of its own.
_REVERT_SEND = """
        MATCH (p:PendingSignup {email: $email})
        WHERE p.code_hash = $code_hash
        SET p = $previous
        SET p.last_sent_at = $now
"""

# Undoes a send that displaced nothing: the record exists only because of it,
# so there is nothing to put back and it goes. Matched on the hash it wrote for
# the same reason as ``_REVERT_SEND``: a slow transport can fail after the
# resend interval has passed, by which time a newer signup for the address may
# have replaced this record and got its own mail out. Deleting by address alone
# took that one with it, and its owner's code stopped working.
_DISCARD_SEND = """
        MATCH (p:PendingSignup {email: $email})
        WHERE p.code_hash = $code_hash
        DELETE p
"""


def _throttle_params(now: int) -> dict:
    """The parameters ``_SEND_GUARD`` reads."""
    return {
        "now": now,
        "max_sends": max_sends(),
        "interval_ms": resend_interval_seconds() * 1000,
    }


async def start_pending_signup(
    email: str, first_name: str, last_name: str, password_hash: str
) -> CodeIssue:
    """Record a signup awaiting verification and return its code and ticket.

    Re-submitting the form for an address that is already pending replaces the
    stored details and invalidates the previous code *and* ticket, so only the
    browser behind the most recent attempt can complete it. The send counter
    deliberately survives that replace: otherwise resubmitting would reset the
    rate limit and defeat it.
    """
    now = _now_ms()
    code = generate_code()
    ticket = generate_ticket()
    result = await _graph().query(
        _START_SIGNUP,
        {
            "email": email,
            "code_hash": hash_code(code),
            "ticket_hash": hash_code(ticket),
            "first_name": first_name,
            "last_name": last_name,
            "password_hash": password_hash,
            "expires_at": now + code_ttl_seconds() * 1000,
            **_throttle_params(now),
        },
    )
    if not result.result_set:
        # Sent to a moment ago, or out of sends while the current code is still
        # live. Which one is not reported: the route answers a refusal exactly
        # like a success, so telling them apart here would only be a way to ask
        # whether a stranger's address has a signup in flight.
        return CodeIssue()

    return CodeIssue(
        code=code,
        first_name=first_name,
        ticket=ticket,
        previous=result.result_set[0][0],
    )


async def refresh_pending_signup(email: str) -> CodeIssue:
    """Issue a fresh code for an existing pending signup.

    Only ever refreshes; it will not create a pending signup, so the resend
    endpoint cannot be used to send mail to an address nobody submitted. A new
    code comes with a fresh attempt budget -- the old one belonged to a code
    that no longer works.
    """
    now = _now_ms()
    code = generate_code()
    result = await _graph().query(
        _REFRESH_SIGNUP,
        {
            "email": email,
            "code_hash": hash_code(code),
            "expires_at": now + code_ttl_seconds() * 1000,
            **_throttle_params(now),
        },
    )
    if not result.result_set:
        # No pending signup, one that has used up its sends, or one that was
        # sent to a moment ago. Also covers losing a race with a verification
        # that just consumed the record. Indistinguishable on purpose.
        return CodeIssue()

    first_name, previous = result.result_set[0]
    return CodeIssue(code=code, first_name=first_name, previous=previous)


async def revert_verification_send(email: str, issue: CodeIssue) -> None:
    """Give back a send whose mail never left. Best-effort; never fatal.

    A send that displaced a record (see ``CodeIssue.displaced``) puts it back
    exactly as it stood, so a transport failure costs the user neither their
    send budget nor the code they may already be holding -- and a voided signup
    keeps the send counters it was kept for. A send that displaced nothing
    created the record, which is then deleted rather than left to burn the rate
    limit on the retry. Either way only the record this send wrote is touched:
    if another request has issued a code since, this is a no-op.
    """
    if not issue.issued:
        return
    params = {"email": email, "code_hash": hash_code(issue.code)}
    if issue.displaced:
        query = _REVERT_SEND
        params.update(previous=issue.previous, now=_now_ms())
    else:
        query = _DISCARD_SEND
    try:
        await _graph().query(query, params)
    except Exception as e:  # pylint: disable=broad-exception-caught
        logging.warning("Could not revert a failed verification send: %s", e)


# Redeems a code, or charges the guess. Checking and charging are one write on
# purpose: writes to a graph are serialised, so a burst of concurrent guesses is
# answered one at a time, each against the count the one before it left. As two
# queries -- check, then charge -- every guess in the burst could pass the check
# before any charge landed, and the attempt limit would bound nothing.
#
# The delete is conditional because an expired record is still worth something:
# the send guard lets a resend revive it, and deleting it here would strand a
# user who typed the right code a minute late -- their resend would quietly do
# nothing, because refreshing only ever MATCHes. A NULL ``expires_at`` fails the
# comparison and so is treated as not live, which is the safe way round. A right
# code that came too late is not charged either: running the budget out on it
# would void the very record the resend needs.
#
# Running out of guesses voids the signup without deleting the node. The code,
# ticket and submitted details go, so nothing about it can be redeemed or
# resent; the send counters and expiry stay. Deleting the node took those with
# it, and the next submission then started a fresh send budget at once, so
# "submit, guess wrong five times" became a loop that mailed an address as fast
# as it could run.
#
# Only a guess carrying the record's current ticket is charged. One with any
# other ticket can never redeem the code, so leaving it uncharged helps nobody
# guess; charging it let a browser holding an *older* signup's ticket for the
# address -- anyone who submitted it first -- spend a newer signup's budget and
# void it without ever holding its ticket. The refusal looks the same either way.
_REDEEM_CODE = """
        MATCH (p:PendingSignup {email: $email})
        WHERE p.attempts < $max_attempts
        WITH p,
             coalesce(p.ticket_hash = $ticket_hash, false) AS ours,
             coalesce(p.code_hash = $code_hash AND p.ticket_hash = $ticket_hash,
                      false) AS matched,
             p.expires_at >= $now AS live,
             p.first_name AS first_name,
             p.last_name AS last_name,
             p.password_hash AS password_hash,
             properties(p) AS snapshot
        SET p.attempts = CASE WHEN ours AND NOT matched THEN p.attempts + 1 ELSE p.attempts END
        WITH p, matched, live, first_name, last_name, password_hash, snapshot,
             ours AND NOT matched AND p.attempts >= $max_attempts AS exhausted
        FOREACH (_ IN CASE WHEN exhausted THEN [1] ELSE [] END |
            SET p.code_hash = NULL,
                p.ticket_hash = NULL,
                p.password_hash = NULL,
                p.first_name = NULL,
                p.last_name = NULL)
        FOREACH (_ IN CASE WHEN matched AND live THEN [1] ELSE [] END | DELETE p)
        RETURN matched, live, first_name, last_name, password_hash, exhausted,
               CASE WHEN matched AND live THEN snapshot ELSE NULL END AS snapshot
"""

# Puts back a signup whose code was redeemed but whose account was never
# created, so that the same code works when the user retries. ON CREATE only:
# if the address has been signed up again in the meantime, the newer signup is
# the one that stands.
# Puts a redeemed signup back unless a newer one holds the address. The record
# is gone once redeemed, so "is there one" cannot tell a newer signup from an
# older restored one; ``generation`` can (see ``_START_SIGNUP``). A signup
# issued after this one was redeemed has a higher one, so a record with a lower
# value can only be an older snapshot put back first -- as when two browsers'
# verifications fail together and the older one restores first. The newest
# snapshot wins in either order, and a live newer signup is never touched. A
# node this query creates has no history, so it always takes the snapshot, and
# a record from before generations existed ranks below any that has one.
_RESTORE_SIGNUP = """
        MERGE (p:PendingSignup {email: $email})
        ON CREATE SET p.generation = -1
        WITH p
        WHERE coalesce(p.generation, -1) < $generation
        SET p = $snapshot
        RETURN count(p) AS restored
"""


async def consume_pending_signup(
    email: str, code: str, ticket: str
) -> Tuple[Optional[PendingSignup], str]:
    """Redeem a verification code exactly once.

    Returns ``(pending, RESULT_OK)`` when the code was live. The node is deleted
    in the same query that reads it, so a replayed code finds nothing -- that,
    not a flag, is what makes it single-use.

    Both halves are required. The code proves the caller reads the address's
    mail; the ticket proves they are the browser that submitted the password
    being redeemed. Without the ticket, anyone could re-submit a stranger's
    pending signup under a password of their own and let the address's owner
    confirm it into an account the submitter can log into.

    A wrong guess is charged against the record's attempt budget in the same
    query that checks it, and running that budget out voids the pending signup.
    That, rather than the length of the code, is what makes six digits enough.
    Only guesses carrying the current ticket are charged: no other guess can
    redeem the code, and charging them would let a stale ticket void the signup.

    Lookup is by code *hash*, an exact match on a stored value, so there is no
    secret-dependent comparison here for timing to leak.
    """
    if not email or not code or not ticket:
        return None, RESULT_INVALID

    result = await _graph().query(
        _REDEEM_CODE,
        {
            "email": email,
            "code_hash": hash_code(code),
            "ticket_hash": hash_code(ticket),
            "max_attempts": max_attempts(),
            "now": _now_ms(),
        },
    )
    if not result.result_set:
        # No pending signup, or one whose guesses are already spent.
        return None, RESULT_INVALID

    matched, live, first_name, last_name, password_hash, exhausted, snapshot = (
        result.result_set[0]
    )
    if not matched:
        if exhausted:
            logging.warning("Pending signup voided after too many wrong codes")
        return None, RESULT_INVALID

    # The record survives an expired code, so the user can ask for a fresh one
    # from the screen they are already on. No attempt is charged either: the
    # code was right, and running the budget out here would delete the very
    # record the resend needs.
    if not live:
        return None, RESULT_EXPIRED

    if not password_hash:
        logging.error("Discarding a malformed pending signup record")
        return None, RESULT_INVALID

    return (
        PendingSignup(
            email=email,
            first_name=first_name or "",
            last_name=last_name or "",
            password_hash=password_hash,
            snapshot=dict(snapshot) if snapshot else None,
        ),
        RESULT_OK,
    )


async def restore_pending_signup(pending: PendingSignup) -> bool:
    """Put back a redeemed signup whose account was never created.

    Redeeming deletes the record before the account is written, so a failure in
    between would otherwise spend the code for nothing: the retry the user is
    told to make finds no record, and neither does a resend. Restoring the
    record exactly as it stood makes the same code work again. Best-effort;
    returns whether the record was put back -- False also when a newer signup
    holds the address, since this code can then never work again either.
    """
    if not pending.snapshot:
        return False
    try:
        result = await _graph().query(
            _RESTORE_SIGNUP,
            {
                "email": pending.email,
                "snapshot": pending.snapshot,
                "generation": pending.snapshot.get("generation") or 0,
            },
        )
        rows = result.result_set
        return bool(rows and rows[0][0])
    except Exception as e:  # pylint: disable=broad-exception-caught
        logging.warning("Could not restore a redeemed pending signup: %s", e)
        return False


def restored_code_expired(pending: PendingSignup) -> bool:
    """Whether the code a restore just put back has run out in the meantime.

    Redeeming checked it was live, but the account write that failed afterwards
    can take long enough for it to expire. The record is back either way --
    with its ticket, so a resend from this browser works -- but the same code
    will not, and telling the user to retry it would send them round once more.
    """
    expires_at = (pending.snapshot or {}).get("expires_at")
    return expires_at is not None and expires_at < _now_ms()


async def discard_pending_signup(email: str) -> None:
    """Drop any pending signup for an address. Best-effort; never fatal.

    Called once an account exists for the address by some other route, so a
    stale code cannot later be redeemed against it.
    """
    try:
        await _graph().query(
            "MATCH (p:PendingSignup {email: $email}) DELETE p", {"email": email}
        )
    except Exception as e:  # pylint: disable=broad-exception-caught
        logging.warning("Could not discard pending signup: %s", e)


def _greeting(first_name: Optional[str]) -> str:
    """``Hi Ada`` when a name is known, plain ``Hi`` when it is not."""
    name = (first_name or "").strip()
    return f"Hi {name}," if name else "Hi,"


async def send_verification_code(
    email: str, first_name: Optional[str], code: str
) -> bool:
    """Mail the verification code. Returns whether it was handed to a transport."""
    minutes = code_ttl_seconds() // 60
    greeting = _greeting(first_name)

    text_body = (
        f"{greeting}\n\n"
        "Your QueryWeaver confirmation code is:\n\n"
        f"    {code}\n\n"
        f"Type it into the tab where you signed up. It works once and expires in "
        f"{minutes} minutes. Your account is not created until you enter it.\n\n"
        "If you did not sign up for QueryWeaver, ignore this message -- no "
        "account exists for this address and none will be created. Never share "
        "this code with anyone.\n"
    )

    html_body = (
        "<html><body>"
        f"<p>{html.escape(greeting)}</p>"
        "<p>Your QueryWeaver confirmation code is:</p>"
        f'<p style="font-size:28px;font-weight:bold;letter-spacing:6px">'
        f"{html.escape(code)}</p>"
        f"<p>Type it into the tab where you signed up. It works once and expires "
        f"in {minutes} minutes. Your account is not created until you enter it.</p>"
        "<p>If you did not sign up for QueryWeaver, ignore this message &mdash; "
        "no account exists for this address and none will be created. Never "
        "share this code with anyone.</p>"
        "</body></html>"
    )

    return await send_mail(
        to=email,
        subject="Your QueryWeaver confirmation code",
        text_body=text_body,
        html_body=html_body,
    )

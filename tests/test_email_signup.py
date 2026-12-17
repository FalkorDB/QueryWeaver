"""Tests for the email signup, verification and resend endpoints.

Two properties are pinned here.

Regression coverage for CVE-2026-10130: signing up with an email that already
belongs to an account (under any provider) must NOT issue a session token, which
would otherwise allow taking over that account without knowing its password.

And the property that replaces it: signup creates nothing at all. It parks the
details and mails a code, and only handing that code back creates the account
and signs the browser in. So an address the registrant does not control never
becomes an account -- and because the code has to come back to the session that
submitted the form, a stranger cannot get someone else to finish a signup they
never started.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from api.auth.browser_session import SESSION_KEY, SIGNUP_TICKET_KEY
from api.auth.email_verification import (
    RESULT_EXPIRED,
    RESULT_INVALID,
    RESULT_OK,
    CodeIssue,
    PendingSignup,
)
from api.auth.user_management import _build_user_merge_query
from api.core.errors import AuthBackendUnavailableError
from api.routes.auth import (
    EmailResendRequest,
    EmailSignupRequest,
    EmailVerifyRequest,
    _email_account_exists,
    email_signup,
    resend_verification_email,
    verify_email,
)

pytestmark = [pytest.mark.unit, pytest.mark.auth]


def _mock_request(signup_ticket="ticket", ticket_email="new@example.com"):
    """Build a minimal mock Request for the signup handler.

    Redeeming a code takes the ticket the browser was handed when it submitted
    the form, so the default request carries one for the address the
    verification tests use. Pass ``signup_ticket=None`` for a browser that never
    started a signup.
    """
    request = MagicMock()
    # The transport helpers read these; default to a plain http request.
    request.headers.get.return_value = None
    request.url.scheme = "http"
    request.base_url = "http://testserver/"
    request.session = {}
    if signup_ticket:
        request.session[SIGNUP_TICKET_KEY] = {
            "email": ticket_email,
            "ticket": signup_ticket,
        }
    return request


def _signup_data(email="victim@example.com"):
    return EmailSignupRequest(
        firstName="Mallory",
        lastName="Attacker",
        email=email,
        password="attacker-password-123",
    )


def _pending(email="new@example.com", snapshot=None):
    return PendingSignup(
        email=email,
        first_name="Ada",
        last_name="Lovelace",
        password_hash="00" * 32,
        snapshot=snapshot,
    )


def _verify_data(email="new@example.com", code="123456"):
    return EmailVerifyRequest(email=email, code=code)


def _set_cookie_header(response):
    return response.headers.get("set-cookie", "") or ""


class TestEmailSignupExistingAccount:
    """An existing account must never be handed a session token via signup."""

    @pytest.mark.asyncio
    @patch("api.routes.auth.discard_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth.start_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_existing_account_is_rejected_without_token(
        self, _enabled, mock_exists, mock_start, mock_discard
    ):
        mock_exists.return_value = True

        response = await email_signup(_mock_request(), _signup_data())

        assert response.status_code == 409
        assert "already exists" in response.body.decode()
        # No session token must be issued for an existing account.
        assert "api_token=" not in _set_cookie_header(response)
        # Nothing may be parked either: a code mailed now would be redeemable
        # against an account that already exists.
        mock_start.assert_not_called()
        # Any code still outstanding for the address is revoked.
        mock_discard.assert_awaited_once()

    @pytest.mark.asyncio
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_existence_check_failure_fails_closed(self, _enabled, mock_exists):
        """If the existence check raises, the handler must not issue a token."""
        mock_exists.side_effect = RuntimeError("db down")

        response = await email_signup(_mock_request(), _signup_data())

        assert response.status_code == 500
        assert "api_token=" not in _set_cookie_header(response)

    @pytest.mark.asyncio
    @patch("api.routes.auth.start_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_an_outage_is_retryable_not_a_bug(self, _enabled, mock_exists, mock_start):
        # 500 would tell the caller the registration is broken, when in fact
        # nothing was decided and retrying is the right move.
        mock_exists.return_value = False
        mock_start.side_effect = AuthBackendUnavailableError("down")

        response = await email_signup(_mock_request(), _signup_data("new@example.com"))

        assert response.status_code == 503
        assert "api_token=" not in _set_cookie_header(response)


class TestEmailSignupPending:
    """Signup mails a code and creates nothing."""

    @pytest.mark.asyncio
    @patch("api.routes.auth.ensure_user_in_organizations", new_callable=AsyncMock)
    @patch("api.routes.auth.send_verification_code", new_callable=AsyncMock)
    @patch("api.routes.auth.start_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_signup_mails_a_code_and_creates_nothing(
        self, _enabled, mock_exists, mock_start, mock_send, mock_ensure
    ):
        mock_exists.return_value = False
        mock_start.return_value = CodeIssue(
            code="123456", first_name="Mallory", ticket="ticket-abc"
        )
        mock_send.return_value = True

        request = _mock_request(signup_ticket=None)
        response = await email_signup(request, _signup_data("new@example.com"))

        # 202, not 201: nothing has been created.
        assert response.status_code == 202
        body = response.body.decode()
        assert '"pending":true' in body.replace(" ", "")
        assert "api_token=" not in _set_cookie_header(response)
        # The whole point: no account and no login until the code comes back.
        # The session holds the signup's ticket and nothing else.
        assert SESSION_KEY not in request.session
        mock_ensure.assert_not_called()

        # The mail carries the raw code, which exists nowhere else.
        assert mock_send.await_args.args[2] == "123456"
        # And the code must not be echoed to the caller: the point of mailing it
        # is that only whoever reads the inbox learns it.
        assert "123456" not in body

    @pytest.mark.asyncio
    @patch("api.routes.auth.send_verification_code", new_callable=AsyncMock)
    @patch("api.routes.auth.start_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_the_ticket_stays_in_the_browser_that_signed_up(
        self, _enabled, mock_exists, mock_start, mock_send
    ):
        # It is the half of the pair that never goes in the mail: whoever else
        # submits this address, only this browser can redeem a code for it.
        mock_exists.return_value = False
        mock_start.return_value = CodeIssue(
            code="123456", first_name="Mallory", ticket="ticket-abc"
        )
        mock_send.return_value = True

        request = _mock_request(signup_ticket=None)
        response = await email_signup(request, _signup_data("new@example.com"))

        assert request.session[SIGNUP_TICKET_KEY] == {
            "email": "new@example.com",
            "ticket": "ticket-abc",
        }
        # Not in the reply, and not in the mail either: it is the cookie.
        assert "ticket-abc" not in response.body.decode()
        assert "ticket-abc" not in mock_send.await_args.args

    @pytest.mark.asyncio
    @patch("api.routes.auth.revert_verification_send", new_callable=AsyncMock)
    @patch("api.routes.auth.discard_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth.send_verification_code", new_callable=AsyncMock)
    @patch("api.routes.auth.start_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_undeliverable_mail_is_reported_and_rolled_back(
        self, _enabled, mock_exists, mock_start, mock_send, mock_discard, mock_revert
    ):
        # Answering 202 here would leave the user waiting for a mail that was
        # never sent, and the dead record would burn the rate limit on retry.
        mock_exists.return_value = False
        mock_start.return_value = CodeIssue(
            code="123456", first_name="Mallory", ticket="ticket-abc"
        )
        mock_send.return_value = False

        response = await email_signup(
            _mock_request(signup_ticket=None), _signup_data("new@example.com")
        )

        assert response.status_code == 503
        # Rolled back by the code this request issued, never by address alone:
        # a newer signup for the address may have been sent in the meantime.
        mock_revert.assert_awaited_once()
        assert mock_revert.await_args.args[1] is mock_start.return_value
        mock_discard.assert_not_called()

    @pytest.mark.asyncio
    @patch("api.routes.auth.revert_verification_send", new_callable=AsyncMock)
    @patch("api.routes.auth.discard_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth.send_verification_code", new_callable=AsyncMock)
    @patch("api.routes.auth.start_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_a_failed_send_does_not_destroy_a_code_already_delivered(
        self, _enabled, mock_exists, mock_start, mock_send, mock_discard, mock_revert
    ):
        # Re-submitting the form displaces a code that did arrive. If the new
        # mail then fails, deleting the record would take the working code with
        # it and leave the user with nothing to type.
        mock_exists.return_value = False
        mock_start.return_value = CodeIssue(
            code="123456",
            first_name="Mallory",
            ticket="ticket-abc",
            previous={"code_hash": "old-hash", "expires_at": 4242, "attempts": 1},
        )
        mock_send.return_value = False

        response = await email_signup(
            _mock_request(signup_ticket=None), _signup_data("new@example.com")
        )

        assert response.status_code == 503
        mock_revert.assert_awaited_once()
        mock_discard.assert_not_called()

    @pytest.mark.asyncio
    @patch("api.routes.auth.revert_verification_send", new_callable=AsyncMock)
    @patch("api.routes.auth.discard_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth.send_verification_code", new_callable=AsyncMock)
    @patch("api.routes.auth.start_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_a_failed_send_keeps_a_voided_signups_send_limit(
        self, _enabled, mock_exists, mock_start, mock_send, mock_discard, mock_revert
    ):
        # A signup voided by running out of guesses keeps no code but does keep
        # its send counters. Deleting it here would reset the send limit.
        mock_exists.return_value = False
        mock_start.return_value = CodeIssue(
            code="123456",
            first_name="Mallory",
            ticket="ticket-abc",
            previous={"email": "new@example.com", "send_count": 2, "attempts": 5},
        )
        mock_send.return_value = False

        response = await email_signup(
            _mock_request(signup_ticket=None), _signup_data("new@example.com")
        )

        assert response.status_code == 503
        mock_revert.assert_awaited_once()
        mock_discard.assert_not_called()

    @pytest.mark.asyncio
    @patch("api.routes.auth.send_verification_code", new_callable=AsyncMock)
    @patch("api.routes.auth.start_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_a_refused_send_reads_exactly_like_a_sent_one(
        self, _enabled, mock_exists, mock_start, mock_send
    ):
        # A 429 here would say "this address has a signup in flight", which is
        # the question /signup/email/resend refuses to answer. Answering it on
        # the way in would give it away just the same.
        mock_exists.return_value = False
        mock_start.return_value = CodeIssue(
            code="123456", first_name="Mallory", ticket="ticket-abc"
        )
        mock_send.return_value = True
        sent = await email_signup(
            _mock_request(signup_ticket=None), _signup_data("new@example.com")
        )

        mock_start.return_value = CodeIssue()
        refused = await email_signup(
            _mock_request(signup_ticket=None), _signup_data("new@example.com")
        )

        assert sent.status_code == refused.status_code == 202
        assert sent.body == refused.body
        assert mock_send.await_count == 1

    @pytest.mark.asyncio
    @patch("api.routes.auth.send_verification_code", new_callable=AsyncMock)
    @patch("api.routes.auth.start_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_a_refused_send_hands_out_no_ticket(
        self, _enabled, mock_exists, mock_start, mock_send
    ):
        # There is no code to go with one, and overwriting the ticket already
        # held would lock this browser out of the signup it did start.
        mock_exists.return_value = False
        mock_start.return_value = CodeIssue()

        request = _mock_request(signup_ticket="held", ticket_email="new@example.com")
        await email_signup(request, _signup_data("new@example.com"))

        assert request.session[SIGNUP_TICKET_KEY]["ticket"] == "held"
        mock_send.assert_not_called()


class TestVerifyEmail:
    """Handing the code back is what creates the account and the session."""

    @pytest.mark.asyncio
    @patch("api.routes.auth.establish_browser_session", return_value=True)
    @patch("api.routes.auth.ensure_user_in_organizations", new_callable=AsyncMock)
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth.consume_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_valid_code_creates_the_account_and_logs_in(
        self, _enabled, mock_consume, mock_exists, mock_ensure, mock_session
    ):
        pending = _pending()
        mock_consume.return_value = (pending, RESULT_OK)
        mock_exists.return_value = False
        mock_ensure.return_value = (True, {"new_identity": True})

        response = await verify_email(_mock_request(), _verify_data())

        assert response.status_code == 200
        mock_ensure.assert_awaited_once()
        # No API token is minted: the session cookie is the browser credential.
        assert mock_ensure.await_args.args[-1] is None
        # The password is written with the identity, not after it: a separate
        # write could fail and leave an account nobody can log into.
        assert mock_ensure.await_args.kwargs["password_hash"] == pending.password_hash
        assert mock_session.call_args.kwargs["provisioned"] is True

    @pytest.mark.asyncio
    @patch("api.routes.auth.establish_browser_session", return_value=True)
    @patch("api.routes.auth.ensure_user_in_organizations", new_callable=AsyncMock)
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth.consume_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_the_spent_ticket_is_dropped(
        self, _enabled, mock_consume, mock_exists, mock_ensure, _session
    ):
        mock_consume.return_value = (_pending(), RESULT_OK)
        mock_exists.return_value = False
        mock_ensure.return_value = (True, {"new_identity": True})

        request = _mock_request()
        await verify_email(request, _verify_data())

        assert SIGNUP_TICKET_KEY not in request.session

    @pytest.mark.asyncio
    @patch("api.routes.auth.ensure_user_in_organizations", new_callable=AsyncMock)
    @patch("api.routes.auth.consume_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_a_code_alone_confirms_nothing(
        self, _enabled, mock_consume, mock_ensure
    ):
        # The attack the ticket exists for: submit someone else's address with a
        # password of your own, and the code that lands in their inbox would
        # otherwise create an account you know the password to. A browser that
        # did not start this signup cannot finish it, whatever it read.
        response = await verify_email(_mock_request(signup_ticket=None), _verify_data())

        assert response.status_code == 400
        mock_consume.assert_not_called()
        mock_ensure.assert_not_called()

    @pytest.mark.asyncio
    @patch("api.routes.auth.consume_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_a_ticket_for_another_address_does_not_travel(
        self, _enabled, mock_consume
    ):
        # Signing up for one address must not confer the right to confirm a
        # pending signup for a different one.
        response = await verify_email(
            _mock_request(ticket_email="other@example.com"), _verify_data()
        )

        assert response.status_code == 400
        mock_consume.assert_not_called()

    @pytest.mark.asyncio
    @patch("api.routes.auth.consume_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_the_code_is_matched_against_the_address_that_was_submitted(
        self, _enabled, mock_consume
    ):
        # A code that redeemed against any pending signup would be a code worth
        # guessing against every one of them at once.
        mock_consume.return_value = (None, RESULT_INVALID)

        await verify_email(
            _mock_request(ticket_email="ada@example.com"),
            _verify_data(email="Ada@Example.com "),
        )

        assert mock_consume.await_args.args == ("ada@example.com", "123456", "ticket")

    @pytest.mark.asyncio
    @patch("api.routes.auth.ensure_user_in_organizations", new_callable=AsyncMock)
    @patch("api.routes.auth.consume_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_wrong_expired_and_replayed_codes_read_identically(
        self, _enabled, mock_consume, mock_ensure
    ):
        # Telling them apart would let a guesser learn when they had found a
        # live signup, and let anyone probe which addresses are mid-signup.
        mock_consume.return_value = (None, RESULT_INVALID)
        wrong = await verify_email(_mock_request(), _verify_data())

        mock_consume.return_value = (None, RESULT_EXPIRED)
        expired = await verify_email(_mock_request(), _verify_data())

        assert wrong.status_code == expired.status_code == 400
        assert wrong.body == expired.body
        mock_ensure.assert_not_called()

    @pytest.mark.asyncio
    @patch("api.routes.auth.ensure_user_in_organizations", new_callable=AsyncMock)
    @patch("api.routes.auth.consume_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_an_empty_code_never_reaches_the_store(
        self, _enabled, mock_consume, mock_ensure
    ):
        response = await verify_email(_mock_request(), _verify_data(code="  "))

        assert response.status_code == 400
        mock_consume.assert_not_called()
        mock_ensure.assert_not_called()

    @pytest.mark.asyncio
    @patch("api.routes.auth.ensure_user_in_organizations", new_callable=AsyncMock)
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth.consume_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_code_for_an_address_that_gained_an_account_is_refused(
        self, _enabled, mock_consume, mock_exists, mock_ensure
    ):
        # Signed up by email, then logged in with Google before confirming. The
        # code must not log anyone into that account.
        mock_consume.return_value = (_pending(), RESULT_OK)
        mock_exists.return_value = True

        response = await verify_email(_mock_request(), _verify_data())

        assert response.status_code == 409
        mock_ensure.assert_not_called()

    @pytest.mark.asyncio
    @patch("api.routes.auth.establish_browser_session", return_value=False)
    @patch("api.routes.auth.ensure_user_in_organizations", new_callable=AsyncMock)
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth.consume_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_unset_session_is_reported_as_a_failure(
        self, _enabled, mock_consume, mock_exists, mock_ensure, _session
    ):
        # Silently reporting success would leave the user logged out with no
        # explanation; the account is real, so logging in still works.
        mock_consume.return_value = (_pending(), RESULT_OK)
        mock_exists.return_value = False
        mock_ensure.return_value = (True, {"new_identity": True})

        response = await verify_email(_mock_request(), _verify_data())

        assert response.status_code == 500

    @pytest.mark.asyncio
    @patch("api.routes.auth.restore_pending_signup", new_callable=AsyncMock, return_value=True)
    @patch("api.routes.auth.establish_browser_session", return_value=True)
    @patch("api.routes.auth.ensure_user_in_organizations", new_callable=AsyncMock)
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth.consume_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_a_failed_account_write_does_not_log_anyone_in(
        self, _enabled, mock_consume, mock_exists, mock_ensure, mock_session, _restore
    ):
        # The account and its password are one write, so a failure leaves
        # nothing behind and the address is still free to sign up again.
        mock_consume.return_value = (_pending(), RESULT_OK)
        mock_exists.return_value = False
        mock_ensure.return_value = (False, None)

        response = await verify_email(_mock_request(), _verify_data())

        assert response.status_code == 500
        mock_session.assert_not_called()

    @pytest.mark.asyncio
    @patch("api.routes.auth.restore_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth.establish_browser_session", return_value=True)
    @patch("api.routes.auth.ensure_user_in_organizations", new_callable=AsyncMock)
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth.consume_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_an_outage_after_redeeming_puts_the_signup_back(
        self, _enabled, mock_consume, mock_exists, mock_ensure, mock_session, mock_restore
    ):
        # Redeeming deleted the record, so without this the retry the 503 asks
        # for would find no signup and the code would be spent for nothing.
        pending = _pending()
        mock_consume.return_value = (pending, RESULT_OK)
        mock_exists.return_value = False
        mock_ensure.side_effect = AuthBackendUnavailableError("down")
        mock_restore.return_value = True

        request = _mock_request()
        response = await verify_email(request, _verify_data())

        assert response.status_code == 503
        mock_restore.assert_awaited_once_with(pending)
        assert SIGNUP_TICKET_KEY in request.session
        mock_session.assert_not_called()

    @pytest.mark.asyncio
    @patch("api.routes.auth.restore_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth.consume_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_a_failed_existence_check_puts_the_signup_back(
        self, _enabled, mock_consume, mock_exists, mock_restore
    ):
        pending = _pending()
        mock_consume.return_value = (pending, RESULT_OK)
        mock_exists.side_effect = AuthBackendUnavailableError("down")
        mock_restore.return_value = True

        request = _mock_request()
        response = await verify_email(request, _verify_data())

        assert response.status_code == 503
        mock_restore.assert_awaited_once_with(pending)
        assert SIGNUP_TICKET_KEY in request.session

    @pytest.mark.asyncio
    @patch("api.routes.auth.restore_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth.establish_browser_session", return_value=True)
    @patch("api.routes.auth.ensure_user_in_organizations", new_callable=AsyncMock)
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth.consume_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_an_account_write_that_did_not_land_puts_the_signup_back(
        self, _enabled, mock_consume, mock_exists, mock_ensure, _session, mock_restore
    ):
        pending = _pending()
        mock_consume.return_value = (pending, RESULT_OK)
        mock_exists.return_value = False
        mock_ensure.return_value = (False, None)
        mock_restore.return_value = True

        request = _mock_request()
        response = await verify_email(request, _verify_data())

        assert response.status_code == 500
        assert "try again" in response.body.decode()
        mock_restore.assert_awaited_once_with(pending)
        assert SIGNUP_TICKET_KEY in request.session

    @pytest.mark.parametrize("failure", ["outage", "lost_write"])
    @pytest.mark.asyncio
    @patch("api.routes.auth.restore_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth.ensure_user_in_organizations", new_callable=AsyncMock)
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth.consume_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_a_restored_code_that_expired_meanwhile_is_not_offered_again(
        self, _enabled, mock_consume, mock_exists, mock_ensure, mock_restore, failure
    ):
        # The record is back with its ticket, so a resend from this browser
        # works -- but the same code will not, so do not ask for a retry of it.
        expired = _pending(snapshot={"expires_at": 1})
        mock_consume.return_value = (expired, RESULT_OK)
        mock_exists.return_value = False
        if failure == "outage":
            mock_ensure.side_effect = AuthBackendUnavailableError("down")
        else:
            mock_ensure.return_value = (False, None)
        mock_restore.return_value = True

        request = _mock_request()
        response = await verify_email(request, _verify_data())

        assert response.status_code == 400
        body = response.body.decode()
        assert "Request a new code" in body
        assert "sign up again" in body
        assert "restart_signup" not in body
        assert SIGNUP_TICKET_KEY in request.session

    @pytest.mark.asyncio
    @patch("api.routes.auth.restore_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth.ensure_user_in_organizations", new_callable=AsyncMock)
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth.consume_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_an_outage_that_also_blocks_the_restore_asks_for_a_new_signup(
        self, _enabled, mock_consume, mock_exists, mock_ensure, mock_restore
    ):
        # The code is spent and could not be put back, so "please retry" would
        # be a promise nothing can keep. Say so, and let the page start over.
        mock_consume.return_value = (_pending(), RESULT_OK)
        mock_exists.return_value = False
        mock_ensure.side_effect = AuthBackendUnavailableError("down")
        mock_restore.return_value = False

        request = _mock_request()
        response = await verify_email(request, _verify_data())

        assert response.status_code == 503
        body = response.body.decode()
        assert '"restart_signup":true' in body
        assert "sign up again" in body
        assert SIGNUP_TICKET_KEY not in request.session

    @pytest.mark.asyncio
    @patch("api.routes.auth.restore_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth.ensure_user_in_organizations", new_callable=AsyncMock)
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth.consume_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_a_lost_write_that_cannot_be_restored_asks_for_a_new_signup(
        self, _enabled, mock_consume, mock_exists, mock_ensure, mock_restore
    ):
        mock_consume.return_value = (_pending(), RESULT_OK)
        mock_exists.return_value = False
        mock_ensure.return_value = (False, None)
        mock_restore.return_value = False

        response = await verify_email(_mock_request(), _verify_data())

        assert response.status_code == 503
        assert '"restart_signup":true' in response.body.decode()

    @pytest.mark.asyncio
    @patch("api.routes.auth.restore_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth.establish_browser_session", return_value=True)
    @patch("api.routes.auth.ensure_user_in_organizations", new_callable=AsyncMock)
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth.consume_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_a_created_account_spends_the_code_for_good(
        self, _enabled, mock_consume, mock_exists, mock_ensure, _session, mock_restore
    ):
        mock_consume.return_value = (_pending(), RESULT_OK)
        mock_exists.return_value = False
        mock_ensure.return_value = (True, {"new_identity": True})

        await verify_email(_mock_request(), _verify_data())

        mock_restore.assert_not_called()

    @pytest.mark.asyncio
    @patch("api.routes.auth.restore_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._email_account_exists", new_callable=AsyncMock)
    @patch("api.routes.auth.consume_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_an_address_that_gained_an_account_spends_the_code_for_good(
        self, _enabled, mock_consume, mock_exists, mock_restore
    ):
        mock_consume.return_value = (_pending(), RESULT_OK)
        mock_exists.return_value = True

        request = _mock_request()
        response = await verify_email(request, _verify_data())

        assert response.status_code == 409
        mock_restore.assert_not_called()
        assert SIGNUP_TICKET_KEY not in request.session

    @pytest.mark.asyncio
    @patch("api.routes.auth.consume_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_backend_outage_is_retryable(self, _enabled, mock_consume):
        mock_consume.side_effect = AuthBackendUnavailableError("down")

        response = await verify_email(_mock_request(), _verify_data())

        assert response.status_code == 503

    @pytest.mark.asyncio
    @patch("api.routes.auth.consume_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=False)
    async def test_disabled_email_auth_redeems_nothing(self, _enabled, mock_consume):
        response = await verify_email(_mock_request(), _verify_data())

        assert response.status_code == 403
        mock_consume.assert_not_called()


class TestResendVerification:
    """The resend endpoint must not become an account-existence oracle."""

    @pytest.mark.asyncio
    @patch("api.routes.auth.send_verification_code", new_callable=AsyncMock)
    @patch("api.routes.auth.refresh_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_pending_address_gets_a_fresh_code(self, _enabled, mock_refresh, mock_send):
        mock_refresh.return_value = CodeIssue(code="654321", first_name="Ada")
        mock_send.return_value = True

        response = await resend_verification_email(
            _mock_request(), EmailResendRequest(email="pending@example.com")
        )

        assert response.status_code == 202
        mock_send.assert_awaited_once()
        assert "654321" not in response.body.decode()

    @pytest.mark.asyncio
    @patch("api.routes.auth.send_verification_code", new_callable=AsyncMock)
    @patch("api.routes.auth.refresh_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_unknown_and_throttled_answer_exactly_like_a_success(
        self, _enabled, mock_refresh, mock_send
    ):
        # Same status and same body either way, or the endpoint would tell an
        # anonymous caller which addresses are mid-signup. The store does not
        # even report which refusal it was, so there is nothing to leak.
        mock_refresh.return_value = CodeIssue(code="654321", first_name="Ada")
        mock_send.return_value = True
        issued = await resend_verification_email(
            _mock_request(), EmailResendRequest(email="pending@example.com")
        )

        mock_refresh.return_value = CodeIssue()
        unknown = await resend_verification_email(
            _mock_request(), EmailResendRequest(email="nobody@example.com")
        )

        refused = await resend_verification_email(
            _mock_request(), EmailResendRequest(email="pending@example.com")
        )

        assert issued.status_code == unknown.status_code == refused.status_code == 202
        assert issued.body == unknown.body == refused.body

    @pytest.mark.asyncio
    @patch("api.routes.auth.send_verification_code", new_callable=AsyncMock)
    @patch("api.routes.auth.refresh_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_unknown_address_is_never_mailed(self, _enabled, mock_refresh, mock_send):
        mock_refresh.return_value = CodeIssue()

        await resend_verification_email(
            _mock_request(), EmailResendRequest(email="nobody@example.com")
        )

        mock_send.assert_not_called()

    @pytest.mark.asyncio
    @patch("api.routes.auth.refresh_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_malformed_address_is_rejected(self, _enabled, mock_refresh):
        response = await resend_verification_email(
            _mock_request(), EmailResendRequest(email="not-an-email")
        )

        assert response.status_code == 400
        mock_refresh.assert_not_called()

    @pytest.mark.asyncio
    @patch("api.routes.auth.refresh_pending_signup", new_callable=AsyncMock)
    @patch("api.routes.auth._is_email_auth_enabled", return_value=True)
    async def test_backend_outage_is_retryable(self, _enabled, mock_refresh):
        mock_refresh.side_effect = AuthBackendUnavailableError("down")

        response = await resend_verification_email(
            _mock_request(), EmailResendRequest(email="pending@example.com")
        )

        assert response.status_code == 503


class TestPasswordIsWrittenWithTheIdentity:
    """The password clause on the identity merge.

    Verification consumes the code before it creates the account, so there is
    no second chance: an account written without its password could neither be
    logged into nor signed up for again.
    """

    def test_no_password_is_written_unless_one_is_given(self):
        assert "password_hash" not in _build_user_merge_query()

    def test_the_password_is_set_as_the_identity_is_created(self):
        query = _build_user_merge_query(include_token=False, include_password=True)
        on_create, on_match = query.split("ON MATCH SET", 1)

        assert "identity.password_hash = $password_hash" in on_create
        # Never on the ON MATCH branch: an identity that already exists keeps
        # the password it already has.
        assert "password_hash" not in on_match


class TestEmailAccountExistsResultHandling:
    """Coverage for how `_email_account_exists` interprets query results.

    The endpoint tests above mock this helper, so they cannot catch a regression
    where the helper misreads the query result and returns a falsy value for an
    existing account -- which would make signup *fail open* and reintroduce
    CVE-2026-10130. The query itself is a UNION that returns one row per matched
    User/Identity, so a non-empty result set means an account exists.

    The query string is not exercised against a live database here (the shared
    async FalkorDB client is not safe across pytest-asyncio's per-test event
    loops); it is validated separately. These tests pin the result handling.
    """

    @staticmethod
    def _patch_graph(result_set):
        graph = MagicMock()
        graph.query = AsyncMock(return_value=MagicMock(result_set=result_set))
        return patch("api.routes.auth.db.select_graph", return_value=graph)

    @pytest.mark.asyncio
    async def test_non_empty_result_means_account_exists(self):
        # UNION yields one row per matching User/Identity node.
        with self._patch_graph([["node-a"], ["node-b"]]):
            assert await _email_account_exists("taken@example.com") is True

    @pytest.mark.asyncio
    async def test_empty_result_means_no_account(self):
        with self._patch_graph([]):
            assert await _email_account_exists("free@example.com") is False

    @pytest.mark.asyncio
    async def test_query_error_propagates_to_fail_closed(self):
        """The helper must not swallow errors, so the endpoint can fail closed."""
        graph = MagicMock()
        graph.query = AsyncMock(side_effect=RuntimeError("db down"))
        with patch("api.routes.auth.db.select_graph", return_value=graph):
            with pytest.raises(RuntimeError):
                await _email_account_exists("err@example.com")

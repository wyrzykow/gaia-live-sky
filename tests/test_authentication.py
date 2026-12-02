"""Account sessions never publish or persist passwords and stay on ESA."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import numpy as np
import requests
from astropy.table import Table

from gaia_live_sky.authentication import ArchiveLogin, ArchiveAuthenticationError, ESA_TAP
from gaia_live_sky.catalogue import TapClient, FIELDS
from gaia_live_sky.server import Application

AUTH = "gaia_live_sky.authentication"
SERVER = "gaia_live_sky.server"


class AuthenticationTests(unittest.TestCase):
    def setUp(self):
        platform = patch(AUTH + ".sys.platform", "darwin")
        platform.start()
        self.addCleanup(platform.stop)
        self.login = ArchiveLogin("test-account", "test-service")

    def test_password_is_form_encoded_in_memory_and_removed_after_login(self):
        session = Mock()
        response = Mock(status_code=200, text="OK", request=Mock(body="temporary encoded secret"))
        def post(url, **kwargs):
            self.assertEqual(url, ESA_TAP.rsplit("/tap", 1)[0] + "/login")
            self.assertEqual(kwargs["data"], {"username": "test-account", "password": "not-a-real-password"})
            self.assertFalse(kwargs["allow_redirects"])
            return response
        session.post.side_effect = post
        with patch(AUTH + ".subprocess.run", return_value=Mock(stdout="not-a-real-password\n")) as keychain:
            self.login.sign_in(session, ESA_TAP)
        self.assertTrue(keychain.call_args.kwargs["capture_output"])
        self.assertNotIn("not-a-real-password", repr(keychain.call_args.args))
        self.assertEqual(session.post.call_args.kwargs["data"], {})
        self.assertIsNone(response.request.body)

    def test_credentials_cannot_be_sent_to_a_mirror(self):
        session = Mock()
        with patch(AUTH + ".subprocess.run") as keychain, self.assertRaises(ArchiveAuthenticationError):
            self.login.sign_in(session, "https://gaia.aip.de/tap")
        keychain.assert_not_called()
        session.post.assert_not_called()

    def test_transport_failure_scrubs_request_and_does_not_expose_details(self):
        session = Mock()
        request = Mock(body="not-a-real-password")
        session.post.side_effect = requests.ConnectionError("not-a-real-password", request=request)
        with patch(AUTH + ".subprocess.run", return_value=Mock(stdout="not-a-real-password")), self.assertRaises(ArchiveAuthenticationError) as error:
            self.login.sign_in(session, ESA_TAP)
        self.assertNotIn("not-a-real-password", str(error.exception))
        self.assertIsNone(request.body)

    def test_keychain_failure_exposes_no_captured_output(self):
        with patch(AUTH + ".subprocess.run", side_effect=subprocess.CalledProcessError(1, "security", output="not-a-real-password")), self.assertRaises(ArchiveAuthenticationError) as error:
            self.login.sign_in(Mock(), ESA_TAP)
        self.assertNotIn("not-a-real-password", str(error.exception))

    def test_rejected_login_fails_without_falling_back_to_anonymous(self):
        session = Mock()
        session.post.return_value = Mock(status_code=401, text="denied", request=Mock())
        with patch(AUTH + ".subprocess.run", return_value=Mock(stdout="not-a-real-password")), self.assertRaises(ArchiveAuthenticationError):
            self.login.sign_in(session, ESA_TAP)
        self.assertEqual(session.post.call_count, 1)

    def test_tap_client_uses_same_authenticated_session_and_logs_out(self):
        login = Mock()
        client = TapClient("public", login=login)
        self.addCleanup(client.close)
        client.session = Mock()
        client.session.get.return_value = Mock(status_code=200, content=b"<availability><available>true</available></availability>")
        columns = Table({"column_name": FIELDS.split(","), "datatype": ["long"] * 6})
        source = Table({"source_id": np.array([9007199254740993], dtype=np.int64)})
        client.query = Mock(side_effect=[(columns, False), (source, False)])
        client.connect()
        self.assertTrue(client.authenticated)
        login.sign_in.assert_called_once_with(client.session, ESA_TAP)
        client.close()
        login.sign_out.assert_called_once_with(client.session, ESA_TAP)
        self.assertFalse(client.authenticated)

    def test_aip_client_ignores_esa_login_configuration(self):
        login = Mock()
        client = TapClient("dr3-aip", login=login)
        self.addCleanup(client.close)
        self.assertIsNone(client.login)
        client.close()
        login.sign_in.assert_not_called()
        login.sign_out.assert_not_called()

    def test_signin_failure_is_a_visible_error_and_state_contains_no_secret_fields(self):
        with tempfile.TemporaryDirectory() as folder, patch(SERVER + ".threading.Thread.start"), patch(SERVER + ".projection_lookup", return_value=np.zeros(1)):
            app = Application(Path(folder), username="test-account", keychain_service="test-service")
            try:
                with patch(SERVER + ".TapClient") as client:
                    client.return_value.connect.side_effect = ArchiveAuthenticationError("ESA account sign-in failed.")
                    app.scan_once()
                self.assertEqual(app.phase, "error")
                state = app.state("release")
                self.assertEqual(state["connection"], {"account": "test-account", "signed_in": False})
                self.assertNotIn("test-service", str(state))
                self.assertNotIn("password", str(state))
            finally:
                app.process_lock.close()

    def test_login_without_a_session_cookie_is_rejected(self):
        session = Mock(cookies={})
        session.post.return_value = Mock(status_code=200, text="OK", request=Mock())
        with patch(AUTH + ".subprocess.run", return_value=Mock(stdout="not-a-real-password")), self.assertRaises(ArchiveAuthenticationError):
            self.login.sign_in(session, ESA_TAP)

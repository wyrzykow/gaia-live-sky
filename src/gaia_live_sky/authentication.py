"""Optional ESA account access; secrets are read from Keychain only in memory."""
import subprocess
import sys

import requests

from .catalogue import CatalogueError, check_rate_limit

ESA_TAP = "https://gea.esac.esa.int/tap-server/tap"


class ArchiveAuthenticationError(CatalogueError):
    pass


class ArchiveLogin:
    def __init__(self, username, keychain_service):
        if not username or not keychain_service:
            raise ValueError("An account name and Keychain service are required together.")
        self.username = username
        self.keychain_service = keychain_service

    def sign_in(self, session, tap):
        if tap != ESA_TAP:
            raise ArchiveAuthenticationError("ESA account credentials cannot be sent to another archive.")
        if sys.platform != "darwin":
            raise ArchiveAuthenticationError("Keychain sign-in requires macOS. Anonymous access is available on all platforms.")
        captured = password = response = fields = None
        try:
            captured = subprocess.run(["security", "find-generic-password", "-a", self.username,
                                       "-s", self.keychain_service, "-w"], capture_output=True,
                                      text=True, check=True, timeout=10)
            password = captured.stdout.rstrip("\n")
            captured = None
            fields = {"username": self.username, "password": password}
            response = session.post(tap.rsplit("/tap", 1)[0] + "/login", data=fields,
                                    timeout=(5, 20), allow_redirects=False)
            check_rate_limit(response)
            if response.status_code != 200 or response.text.strip() != "OK" or not session.cookies:
                raise ArchiveAuthenticationError("ESA account sign-in failed. Check the saved Keychain credentials.")
        except requests.RequestException as exc:
            if getattr(exc, "request", None) is not None:
                exc.request.body = None
            raise ArchiveAuthenticationError("ESA account sign-in could not connect. Credentials are not shown.") from None
        except (subprocess.SubprocessError, OSError):
            raise ArchiveAuthenticationError("Could not read the archive password from macOS Keychain.") from None
        finally:
            password = captured = None
            if fields is not None:
                fields.clear()
            if response is not None and getattr(response, "request", None) is not None:
                response.request.body = None

    def sign_out(self, session, tap):
        if tap == ESA_TAP:
            try:
                session.post(tap.rsplit("/tap", 1)[0] + "/logout", data={}, timeout=(5, 10), allow_redirects=False)
            except requests.RequestException:
                pass

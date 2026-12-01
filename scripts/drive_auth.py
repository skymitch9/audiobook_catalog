"""
Shared Google Drive OAuth helper.
Handles credential management for Drive API access (read + write).

Setup:
1. Enable Google Drive API: https://console.cloud.google.com/apis/library/drive.googleapis.com
2. Create OAuth 2.0 Client ID (Desktop app): https://console.cloud.google.com/apis/credentials
3. Download JSON and save as 'credentials.json' in this directory (scripts/)
4. Run `python scripts/drive_auth.py` at a terminal once, to sign in in a browser

⚠️ IMPORTING THIS MODULE CAN NEVER OPEN A BROWSER (incident 2026-11-30, see
app/core/run_mode.py). `get_credentials()` refreshes the stored token or raises:
  * DriveUnavailable    - Google could not be reached; the next run retries;
  * DriveReauthRequired - a person has to run step 4.
Only `python scripts/drive_auth.py` itself signs in, and it refuses without a
terminal or with SYNC_NON_INTERACTIVE=1.

DRIVE_TOKEN_PATH / DRIVE_CREDENTIALS_PATH move the two files (a container mounts
them from a folder of their own). Defaults are unchanged.
"""

from __future__ import annotations

import functools
import os
import sys
import tempfile
from pathlib import Path

from google.auth.exceptions import GoogleAuthError, RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.http import build_http

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR.parent) not in sys.path:  # run as a plain script
    sys.path.insert(0, str(SCRIPTS_DIR.parent))
from app.core.run_mode import DriveAuthError, DriveReauthRequired, DriveUnavailable, browser_allowed  # noqa: E402

# Read + write files and folders the app created or user granted access to.
# If you change scopes, delete token.json to re-authorize.
SCOPES = [
    "https://www.googleapis.com/auth/drive.file",
    "https://www.googleapis.com/auth/drive",
]

TOKEN_PATH = Path(os.getenv("DRIVE_TOKEN_PATH") or (SCRIPTS_DIR / "token.json"))
CREDENTIALS_PATH = Path(os.getenv("DRIVE_CREDENTIALS_PATH") or (SCRIPTS_DIR / "credentials.json"))

# No Drive call may wait on a silent server longer than this per answer. Both
# libraries have a default (120 s, 60 s); saying it here keeps it when they change.
REFRESH_TIMEOUT_S = 30
HTTP_TIMEOUT_S = 60

_SIGN_IN = "a person must run `python scripts/drive_auth.py` at a terminal on this machine"


def _save_token(creds: Credentials) -> None:
    """Replace the token file whole. A kill mid-write used to leave it
    truncated, and a truncated token is a lost sign-in."""
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(TOKEN_PATH.parent), prefix=TOKEN_PATH.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(creds.to_json())
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, TOKEN_PATH)
    except OSError:
        os.unlink(tmp)
        raise


def get_credentials() -> Credentials:
    """The stored sign-in, refreshed if it expired. Raises DriveAuthError (one
    of its two kinds) instead of asking anybody anything."""
    if not TOKEN_PATH.exists():
        raise DriveReauthRequired(f"no Google Drive sign-in on this machine - {_SIGN_IN}")
    try:
        creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
    except (ValueError, OSError) as e:
        raise DriveReauthRequired(f"the Google Drive token file is unreadable ({type(e).__name__}) - {_SIGN_IN}")

    if creds.valid:
        return creds
    if not creds.refresh_token:
        raise DriveReauthRequired(f"the Google Drive sign-in expired and cannot be refreshed - {_SIGN_IN}")

    try:
        creds.refresh(functools.partial(Request(), timeout=REFRESH_TIMEOUT_S))
    except RefreshError as e:
        if getattr(e, "retryable", False):
            raise DriveUnavailable(f"Google refused the token refresh for now ({e}) - the next run retries")
        raise DriveReauthRequired(f"Google rejected the stored sign-in ({e}) - {_SIGN_IN}")
    except (GoogleAuthError, OSError) as e:
        # TransportError, DNS, a timeout: the network, not the sign-in. Never
        # re-authorise on this and never touch the token file.
        raise DriveUnavailable(f"could not reach Google to refresh the Drive token "
                               f"({type(e).__name__}) - the next run retries")
    try:
        _save_token(creds)
    except OSError as e:
        # The refreshed token works in memory and the stored refresh token is
        # still good, so this costs the next run one refresh and nothing else.
        print(f"  [WARN] Drive token refreshed but not saved: {type(e).__name__}")
    return creds


def sign_in() -> Credentials:
    """The browser flow. Reached from this file's command line and nowhere else."""
    if not browser_allowed():
        raise DriveReauthRequired(
            "refusing to open a browser: this is not an interactive terminal "
            "(or SYNC_NON_INTERACTIVE is set)"
        )
    if not CREDENTIALS_PATH.exists():
        raise DriveReauthRequired(
            f"{CREDENTIALS_PATH.name} not found - create an OAuth 2.0 Client ID (Desktop app) at "
            "https://console.cloud.google.com/apis/credentials and save its JSON there"
        )
    from google_auth_oauthlib.flow import InstalledAppFlow

    creds = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_PATH), SCOPES).run_local_server(port=0)
    _save_token(creds)
    return creds


def build_drive_service():
    """A Google Drive v3 service. Raises DriveAuthError - see get_credentials."""
    http = build_http()
    http.timeout = HTTP_TIMEOUT_S
    return build("drive", "v3", http=AuthorizedHttp(get_credentials(), http=http))


def main() -> int:
    print("Authenticating with Google Drive...")
    try:
        try:
            get_credentials()
            print("The stored sign-in works. Nothing to do.")
            return 0
        except DriveReauthRequired as e:
            print(f"Sign-in needed: {e}")
        sign_in()
    except DriveAuthError as e:
        print(f"Authentication failed: {e}")
        return e.exit_code
    print(f"Authentication successful! Token saved to {TOKEN_PATH.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

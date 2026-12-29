"""skylight_api — async Python client for the Skylight Calendar API.

Designed for Home Assistant integrations: aiohttp-native, accepts an external
ClientSession, and rotates tokens through a callback so the caller can persist
them.

Example:
    from skylight_api import SkylightAPI, exchange_refresh_token

    tokens = await exchange_refresh_token(session, refresh_token)
    api = SkylightAPI(session, tokens["access_token"], tokens["refresh_token"])
    frames = await api.get_frames()
"""

from .auth import authorize_url, extract_code, pkce_pair
from .client import (
    SkylightAPI,
    TokenUpdateCallback,
    auth_error_message,
    data_rows,
    exchange_authorization_code,
    exchange_refresh_token,
    frame_plus,
    message_row,
)
from .const import (
    API_VERSION,
    BASE_URL,
    CHORE_COMPLETE_STATUSES,
    CHORE_STATUS_COMPLETE,
    CHORE_STATUS_PENDING,
    MESSAGE_VOICE_KINDS,
    MESSAGE_VOICE_KIRK,
    MESSAGE_VOICE_PARENT,
    MESSAGE_VOICE_SILENT,
    OAUTH_AUTHORIZE_URL,
    OAUTH_CLIENT_ID,
    OAUTH_REDIRECT_URI,
    OAUTH_SCOPE,
    OAUTH_URL,
)
from .exceptions import SkylightAPIError, SkylightAuthError, SkylightError
from .password_login import (
    SkylightInvalidCredentials,
    SkylightInvalidMfaCode,
    SkylightLoginError,
    SkylightMfaRequired,
    async_answer_mfa_challenge,
    async_fetch_authorization_code,
)

__version__ = "0.3.1"

__all__ = [
    # Client
    "SkylightAPI",
    "TokenUpdateCallback",
    "auth_error_message",
    "data_rows",
    "frame_plus",
    "message_row",
    # OAuth helpers
    "authorize_url",
    "extract_code",
    "pkce_pair",
    "exchange_authorization_code",
    "exchange_refresh_token",
    # Password sign-in
    "async_answer_mfa_challenge",
    "async_fetch_authorization_code",
    # Constants
    "API_VERSION",
    "BASE_URL",
    "CHORE_COMPLETE_STATUSES",
    "CHORE_STATUS_COMPLETE",
    "CHORE_STATUS_PENDING",
    "MESSAGE_VOICE_KINDS",
    "MESSAGE_VOICE_KIRK",
    "MESSAGE_VOICE_PARENT",
    "MESSAGE_VOICE_SILENT",
    "OAUTH_AUTHORIZE_URL",
    "OAUTH_CLIENT_ID",
    "OAUTH_REDIRECT_URI",
    "OAUTH_SCOPE",
    "OAUTH_URL",
    # Exceptions
    "SkylightError",
    "SkylightAuthError",
    "SkylightAPIError",
    "SkylightLoginError",
    "SkylightInvalidCredentials",
    "SkylightMfaRequired",
    "SkylightInvalidMfaCode",
]

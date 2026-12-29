"""User-facing error translation for Skylight write surfaces.

SkylightAuthError and SkylightAPIError are sibling classes — neither
subclasses the other — so a write path that catches only SkylightAPIError
lets auth failures escape as raw tracebacks, shown as a generic internal
error exactly when the user needs the "re-authenticate" hint. Transport
failures are already wrapped into SkylightAPIError by the client, so these
two are the only exception types a write path has to handle.
"""
from __future__ import annotations

from typing import NoReturn

from homeassistant.exceptions import HomeAssistantError

from .lib.skylight_api import SkylightAuthError, auth_error_message


def raise_write_error(
    err: Exception, *, auth_action: str, api_message: str
) -> NoReturn:
    """Re-raise ``err`` as HomeAssistantError, distinguishing auth failures."""
    if isinstance(err, SkylightAuthError):
        raise HomeAssistantError(auth_error_message(auth_action)) from err
    raise HomeAssistantError(api_message) from err

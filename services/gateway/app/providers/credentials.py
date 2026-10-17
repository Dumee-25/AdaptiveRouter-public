"""Opening a provider credential, the one place it happens.

A credential is stored sealed to a public key and bound to the organization and
provider account that own it. It is opened with the gateway's private key at the
moment it is about to be sent to that provider (to serve a request, or to verify
the account), kept only in the local ``Deployment`` built for that call, and never
logged or returned. The only thing a caller learns from a failure is that it
failed: a rotated-out key, a copied row and tampering look the same.
"""

import logging
from uuid import UUID

from tenax_security.vault import CredentialOpener, VaultError, credential_context

logger = logging.getLogger("tenax.gateway.credentials")


class CredentialUnusable(Exception):
    """The stored credential could not be opened for this organization and account."""


def open_credential(
    opener: CredentialOpener, *, org_id: UUID, provider_account_id: UUID, sealed: bytes
) -> str:
    try:
        return opener.open(sealed, context=credential_context(org_id, provider_account_id))
    except VaultError:
        # The account id lets an operator find the row; nothing else is recorded.
        logger.error(
            "the credential of provider account %s could not be opened", provider_account_id
        )
        raise CredentialUnusable from None

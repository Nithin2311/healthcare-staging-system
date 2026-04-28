"""
Field-level encryption for PHI columns.

Uses Fernet (AES-128-CBC + HMAC-SHA256) from the `cryptography` package.
The key is read from FIELD_ENCRYPTION_KEY environment variable.

Generate a key:
    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

All PHI TextFields (raw_ocr_text, summaries, audit trail values) are encrypted
transparently — the application code reads/writes plain strings; encryption and
decryption happen automatically at the ORM layer.
"""

import os
from cryptography.fernet import Fernet, InvalidToken
from django.db import models


def _get_fernet() -> Fernet:
    key = os.environ.get("FIELD_ENCRYPTION_KEY", "").strip()
    if not key:
        raise RuntimeError(
            "FIELD_ENCRYPTION_KEY is not set. "
            "Generate one with: python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
        )
    return Fernet(key.encode())


class EncryptedTextField(models.TextField):
    """
    A TextField that transparently encrypts values before writing to the
    database and decrypts them on read.

    - Encryption: Fernet (AES-128-CBC, PKCS7 padding, HMAC-SHA256 authentication)
    - Key source: FIELD_ENCRYPTION_KEY environment variable
    - Backward compatibility: values that fail decryption (pre-encryption rows)
      are returned as-is so existing records don't break.
    """

    def get_prep_value(self, value):
        """Encrypt before writing to the database."""
        if value is None:
            return None
        return _get_fernet().encrypt(str(value).encode("utf-8")).decode("utf-8")

    def from_db_value(self, value, expression, connection):
        """Decrypt when reading from the database."""
        return self._decrypt(value)

    def to_python(self, value):
        return self._decrypt(value)

    @staticmethod
    def _decrypt(value):
        if value is None:
            return None
        try:
            return _get_fernet().decrypt(value.encode("utf-8")).decode("utf-8")
        except (InvalidToken, Exception):
            # Row predates encryption — return plaintext as-is.
            return value

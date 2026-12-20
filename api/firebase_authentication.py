import os
from functools import lru_cache

import firebase_admin
from fastapi import Header, HTTPException, status
from firebase_admin import auth, credentials


CREDENTIALS_PATH = os.getenv(
    "FIREBASE_CREDENTIALS",
    "/run/secrets/firebase_credentials"
)


@lru_cache(maxsize=1)
def initialise_firebase():
    """Initialise the Firebase Admin SDK once per process.

    When FIREBASE_AUTH_EMULATOR_HOST is set, the SDK talks to the local Auth
    emulator and only needs a project id, which is useful for automated tests.
    """
    if firebase_admin._apps:
        return firebase_admin.get_app()

    if os.getenv("FIREBASE_AUTH_EMULATOR_HOST"):
        return firebase_admin.initialize_app(
            options={
                "projectId": os.getenv(
                    "FIREBASE_PROJECT_ID",
                    "demo-ai-archive"
                )
            }
        )

    return firebase_admin.initialize_app(
        credentials.Certificate(CREDENTIALS_PATH)
    )


def firebase_status() -> str:
    """Return "firebase" when authentication is ready, otherwise the reason."""
    try:
        initialise_firebase()
        return "firebase"
    except Exception:
        return "firebase-not-configured"


def verify_firebase_token(id_token: str) -> dict:
    """Verify a Firebase ID token and return its decoded claims.

    Raises HTTP 401 for any invalid, expired or revoked token and HTTP 503 when
    the backend has no usable Firebase credentials.
    """
    try:
        initialise_firebase()
    except Exception:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "Authentication service is not configured"
        )

    try:
        return auth.verify_id_token(id_token, clock_skew_seconds=10)
    except Exception:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Invalid or expired authentication token",
            headers={"WWW-Authenticate": "Bearer"}
        )


def get_current_user(
    authorization: str | None = Header(None, alias="Authorization")
) -> dict:
    """FastAPI dependency that returns the authenticated Firebase user.

    A missing header returns 401 rather than FastAPI's default 422.
    """
    scheme, _, token = (authorization or "").partition(" ")

    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Expected 'Authorization: Bearer <Firebase ID token>'",
            headers={"WWW-Authenticate": "Bearer"}
        )

    claims = verify_firebase_token(token.strip())

    return {
        "uid": claims["uid"],
        "email": claims.get("email"),
        "email_verified": claims.get("email_verified", False),
        "provider": claims.get("firebase", {}).get("sign_in_provider")
    }

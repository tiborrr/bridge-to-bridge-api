import logging

from fastapi import Depends, HTTPException, WebSocket, WebSocketException, status
from fastapi.security import OAuth2PasswordBearer
from keycloak import KeycloakAdmin, KeycloakOpenID

from bridge_to_bridge_api.core.config import get_settings

logger = logging.getLogger(__name__)

WS_CLOSE_UNAUTHORIZED = 4401
WS_CLOSE_FORBIDDEN = 4403


def get_keycloak_admin() -> KeycloakAdmin:
    """Admin client for the app realm.

    In production the API authenticates as the service account of the
    KEYCLOAK_ADMIN_CLIENT_ID client in the app realm, which only holds the
    realm-management roles it needs (manage-users, view-users). The master
    admin login is only a fallback for local development, when no client
    secret is configured.
    """
    settings = get_settings()
    if settings.KEYCLOAK_ADMIN_CLIENT_SECRET:
        return KeycloakAdmin(
            server_url=settings.KEYCLOAK_SERVER_URL,
            realm_name=settings.KEYCLOAK_REALM,
            client_id=settings.KEYCLOAK_ADMIN_CLIENT_ID,
            client_secret_key=settings.KEYCLOAK_ADMIN_CLIENT_SECRET,
            verify=True,
        )
    # Log in to master, but manage the app realm. (Assigning admin.realm_name
    # afterwards has no effect in python-keycloak 7, so users were created in master.)
    return KeycloakAdmin(
        server_url=settings.KEYCLOAK_SERVER_URL,
        realm_name=settings.KEYCLOAK_REALM,
        user_realm_name="master",
        client_id="admin-cli",
        username=settings.KEYCLOAK_ADMIN_USERNAME,
        password=settings.KEYCLOAK_ADMIN_PASSWORD,
        verify=True,
    )


def get_keycloak_openid() -> KeycloakOpenID:
    settings = get_settings()
    return KeycloakOpenID(
        server_url=settings.KEYCLOAK_SERVER_URL,
        client_id=settings.KEYCLOAK_CLIENT_ID,
        realm_name=settings.KEYCLOAK_REALM,
        verify=True,
    )


oauth2_scheme = OAuth2PasswordBearer(
    tokenUrl=f"{get_settings().KEYCLOAK_SERVER_URL}/realms/{get_settings().KEYCLOAK_REALM}/protocol/openid-connect/token",
)


async def get_current_user(
    token: str = Depends(oauth2_scheme),
    keycloak_openid: KeycloakOpenID = Depends(get_keycloak_openid),
):
    try:
        # Decode and verify token
        payload = keycloak_openid.decode_token(token)
        return payload
    except Exception as e:
        logger.error(f"Token validation failed: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Could not validate credentials: {e}",
            headers={"WWW-Authenticate": "Bearer"},
        ) from e


def extract_websocket_token(websocket: WebSocket) -> str | None:
    query_token = websocket.query_params.get("token")
    if query_token and query_token.strip():
        return query_token.strip()

    auth_header = websocket.headers.get("authorization")
    if auth_header:
        scheme, _, credentials = auth_header.strip().partition(" ")
        if scheme.lower() == "bearer" and credentials.strip():
            return credentials.strip()

    return None


async def get_current_user_ws(
    websocket: WebSocket,
    keycloak_openid: KeycloakOpenID = Depends(get_keycloak_openid),
) -> dict[str, object]:
    token = extract_websocket_token(websocket)
    if not token:
        raise WebSocketException(
            code=WS_CLOSE_UNAUTHORIZED,
            reason="Missing authentication token",
        )

    try:
        payload = keycloak_openid.decode_token(token)
    except Exception as e:
        logger.warning("WebSocket token validation failed: %s", e)
        raise WebSocketException(
            code=WS_CLOSE_UNAUTHORIZED,
            reason="Invalid or expired authentication token",
        ) from e

    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("sub"), str)
        or not payload["sub"]
    ):
        raise WebSocketException(
            code=WS_CLOSE_UNAUTHORIZED,
            reason="Invalid authentication token payload",
        )

    return {str(key): value for key, value in payload.items()}

"""Share Azure CLI tokens across the report's short-lived SDK clients."""

from __future__ import annotations

from threading import Lock
from time import time
from typing import Any

from azure.core.credentials import AccessToken, AccessTokenInfo, TokenRequestOptions
from azure.identity import AzureCliCredential


class CachedAzureCliCredential(AzureCliCredential):
    """Serialize CLI token requests and cache tokens in memory until refresh is due."""

    def __init__(self, *, process_timeout: int = 60) -> None:
        super().__init__(process_timeout=process_timeout)
        self._tokens: dict[
            tuple[tuple[str, ...], str | None, str | None, bool], AccessTokenInfo
        ] = {}
        self._lock = Lock()

    def get_token_info(
        self, *scopes: str, options: TokenRequestOptions | None = None,
    ) -> AccessTokenInfo:
        options = options.copy() if options is not None else {}
        key = (
            scopes, options.get("tenant_id"), options.get("claims"),
            options.get("enable_cae", False),
        )
        with self._lock:
            token = self._tokens.get(key)
            now = time()
            if (
                token is not None and token.expires_on > now + 300
                and (token.refresh_on is None or token.refresh_on > now)
            ):
                return token
            token = super().get_token_info(*scopes, options=options)
            self._tokens[key] = token
            return token

    def get_token(
        self, *scopes: str, claims: str | None = None,
        tenant_id: str | None = None, enable_cae: bool = False, **kwargs: Any,
    ) -> AccessToken:
        if kwargs:
            with self._lock:
                return super().get_token(
                    *scopes, claims=claims, tenant_id=tenant_id,
                    enable_cae=enable_cae, **kwargs,
                )
        options: TokenRequestOptions = {"enable_cae": enable_cae}
        if claims is not None:
            options["claims"] = claims
        if tenant_id is not None:
            options["tenant_id"] = tenant_id
        token = self.get_token_info(*scopes, options=options)
        return AccessToken(token.token, token.expires_on)

    def close(self) -> None:
        with self._lock:
            self._tokens.clear()
        super().close()

    def __exit__(self, *_args: Any) -> None:
        self.close()

"""Select existing Azure sign-ins without changing their default contexts."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from threading import Lock
from time import time
from typing import Any, Literal
from uuid import UUID

from azure.core.credentials import AccessToken, TokenCredential
from azure.identity import AzureCliCredential, AzurePowerShellCredential, CredentialUnavailableError

CredentialSource = Literal["azure-cli", "azure-powershell"]
CREDENTIAL_SOURCES = ("azure-cli", "azure-powershell")
PROCESS_TIMEOUT = 30

_POWERSHELL_TENANT = """
$ErrorActionPreference = 'Stop'
Import-Module Az.Accounts -MinimumVersion 2.2.0 -ErrorAction Stop
$context = Get-AzContext -ErrorAction Stop
if ($null -eq $context -or $null -eq $context.Tenant) {
    throw 'No default Azure PowerShell context. Sign in with Connect-AzAccount.'
}
ConvertTo-Json -Compress -InputObject ([string]$context.Tenant.Id)
"""


def validate_tenant_id(value: str) -> str:
    try:
        return str(UUID(value))
    except ValueError as exc:
        raise ValueError("Tenant ID must be a UUID.") from exc


def _default_tenant(source: CredentialSource) -> str:
    if source == "azure-cli":
        executable = shutil.which("az")
        if executable is None:
            raise CredentialUnavailableError("Azure CLI is not installed or is not on PATH.")
        command = [executable, "account", "show", "--query", "tenantId", "--output", "json", "--only-show-errors"]
        if os.name == "nt" and executable.lower().endswith((".cmd", ".bat")):
            command = [
                os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c",
                "az account show --query tenantId --output json --only-show-errors",
            ]
    else:
        executable = shutil.which("pwsh")
        if executable is None and os.name == "nt":
            executable = shutil.which("powershell")
        if executable is None:
            raise CredentialUnavailableError("PowerShell is not installed or is not on PATH.")
        command = [
            executable, "-NoProfile", "-NonInteractive", "-Command", _POWERSHELL_TENANT,
        ]
    guidance = (
        "Sign in with az login or provide --tenant-id."
        if source == "azure-cli" else
        "Ensure Connect-AzAccount has a saved context visible to a new PowerShell process, or provide --tenant-id."
    )
    try:
        completed = subprocess.run(
            command, check=True, capture_output=True, text=True,
            encoding="utf-8-sig", errors="replace",
            stdin=subprocess.DEVNULL, timeout=PROCESS_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise CredentialUnavailableError(
            f"Cannot resolve the default tenant from {source}. {guidance}"
        ) from exc
    try:
        resolved = json.loads(completed.stdout)
        if not isinstance(resolved, str):
            raise ValueError("Default tenant is not a string.")
        return validate_tenant_id(resolved)
    except ValueError as exc:
        raise CredentialUnavailableError(
            f"No valid default tenant was returned by {source}. {guidance}"
        ) from exc


class CachedCredential:
    """Cache scope/tenant token requests; forward other request options uncached."""

    def __init__(self, credential: TokenCredential) -> None:
        self._credential = credential
        self._tokens: dict[tuple[tuple[str, ...], str | None], AccessToken] = {}
        self._lock = Lock()

    def get_token(self, *scopes: str, **kwargs: Any) -> AccessToken:
        if (
            set(kwargs).difference({"tenant_id", "claims", "enable_cae"})
            or kwargs.get("claims") is not None
            or kwargs.get("enable_cae", False) is not False
        ):
            return self._credential.get_token(*scopes, **kwargs)
        key = (scopes, kwargs.get("tenant_id"))
        with self._lock:
            token = self._tokens.get(key)
            if token is None or token.expires_on <= time() + 300:
                token = self._credential.get_token(*scopes, **kwargs)
                self._tokens[key] = token
            return token


@dataclass(frozen=True)
class AuthContext:
    credential: TokenCredential
    source: CredentialSource
    tenant_id: str


def create_auth_context(
    *,
    source: CredentialSource = "azure-cli",
    tenant_id: str | None = None,
    cache_tokens: bool = False,
) -> AuthContext:
    if source not in CREDENTIAL_SOURCES:
        raise ValueError(f"Unknown Azure credential source: {source!r}.")
    resolved = validate_tenant_id(tenant_id) if tenant_id is not None else _default_tenant(source)
    credential: TokenCredential = (
        AzurePowerShellCredential(tenant_id=resolved, process_timeout=PROCESS_TIMEOUT)
        if source == "azure-powershell" else
        AzureCliCredential(tenant_id=resolved, process_timeout=PROCESS_TIMEOUT)
    )
    if cache_tokens:
        credential = CachedCredential(credential)
    return AuthContext(credential=credential, source=source, tenant_id=resolved)

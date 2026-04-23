"""
Nous Portal OAuth2 device-code flow + token refresh + agent key minting.

Handles the full lifecycle:
  1. Device code auth (interactive first run)
  2. Access token refresh (automatic when expiring)
  3. Agent key minting (short-lived inference API key)
  4. Token persistence (JSON file)
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
import threading
import webbrowser
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

logger = logging.getLogger(__name__)

# --- Defaults from Hermes source (auth.py) ---
DEFAULT_PORTAL_URL = "https://portal.nousresearch.com"
DEFAULT_INFERENCE_URL = "https://inference-api.nousresearch.com/v1"
DEFAULT_CLIENT_ID = "hermes-cli"
DEFAULT_SCOPE = "inference:mint_agent_key"
POLL_INTERVAL_CAP = 5  # seconds max between polls
TOKEN_REFRESH_SKEW = 120  # refresh 2 min before expiry
AGENT_KEY_MIN_TTL = 30 * 60  # 30 min minimum agent key TTL


@dataclass
class NousState:
    """Persisted OAuth state."""
    access_token: str = ""
    refresh_token: str = ""
    client_id: str = DEFAULT_CLIENT_ID
    scope: str = DEFAULT_SCOPE
    token_type: str = "Bearer"
    portal_base_url: str = DEFAULT_PORTAL_URL
    inference_base_url: str = DEFAULT_INFERENCE_URL
    obtained_at: Optional[str] = None
    expires_at: Optional[str] = None
    expires_in: Optional[int] = None
    agent_key: str = ""
    agent_key_id: str = ""
    agent_key_expires_at: Optional[str] = None
    agent_key_expires_in: Optional[int] = None
    agent_key_obtained_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "client_id": self.client_id,
            "scope": self.scope,
            "token_type": self.token_type,
            "portal_base_url": self.portal_base_url,
            "inference_base_url": self.inference_base_url,
            "obtained_at": self.obtained_at,
            "expires_at": self.expires_at,
            "expires_in": self.expires_in,
            "agent_key": self.agent_key,
            "agent_key_id": self.agent_key_id,
            "agent_key_expires_at": self.agent_key_expires_at,
            "agent_key_expires_in": self.agent_key_expires_in,
            "agent_key_obtained_at": self.agent_key_obtained_at,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "NousState":
        return cls(**{k: data.get(k, v) for k, v in cls.__dataclass_fields__.items()})

    @property
    def has_tokens(self) -> bool:
        return bool(self.access_token)

    @property
    def access_expiring(self) -> bool:
        return self._is_expiring(self.expires_at, TOKEN_REFRESH_SKEW)

    @property
    def agent_key_usable(self) -> bool:
        return not self._is_expiring(self.agent_key_expires_at, -AGENT_KEY_MIN_TTL)

    @staticmethod
    def _is_expiring(expires_at: Optional[str], skew: int) -> bool:
        if not expires_at:
            return True
        try:
            ts = datetime.fromisoformat(expires_at.replace("Z", "+00:00")).timestamp()
            return ts <= (time.time() + skew)
        except (ValueError, TypeError):
            return True


class NousAuth:
    """
    Manages Nous Portal OAuth tokens and agent keys.

    Usage:
        auth = NousAuth(state_file="~/.nous-proxy/state.json")
        api_key = auth.get_api_key()  # returns current agent key, refreshing if needed
    """

    def __init__(
        self,
        state_file: str = "~/.nous-proxy/state.json",
        portal_url: Optional[str] = None,
        inference_url: Optional[str] = None,
        client_id: Optional[str] = None,
        scope: Optional[str] = None,
        insecure: bool = False,
    ):
        self._state_path = Path(state_file).expanduser()
        self._lock = threading.Lock()
        self._http_lock = threading.Lock()

        # Config overrides
        self._portal_url = portal_url or os.getenv("NOUS_PORTAL_URL") or DEFAULT_PORTAL_URL
        self._inference_url = inference_url or os.getenv("NOUS_INFERENCE_URL") or DEFAULT_INFERENCE_URL
        self._client_id = client_id or os.getenv("NOUS_CLIENT_ID") or DEFAULT_CLIENT_ID
        self._scope = scope or os.getenv("NOUS_SCOPE") or DEFAULT_SCOPE
        self._insecure = insecure

        self._state = self._load_state()

    # -------------------------------------------------------------------------
    # Persistence
    # -------------------------------------------------------------------------

    def _load_state(self) -> NousState:
        if self._state_path.exists():
            try:
                data = json.loads(self._state_path.read_text())
                return NousState.from_dict(data)
            except Exception as exc:
                logger.warning("Failed to load state: %s", exc)
        return NousState(
            portal_base_url=self._portal_url,
            inference_base_url=self._inference_url,
            client_id=self._client_id,
            scope=self._scope,
        )

    def _save_state(self) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        self._state_path.write_text(json.dumps(self._state.to_dict(), indent=2) + "\n")
        self._state_path.chmod(0o600)

    # -------------------------------------------------------------------------
    # Device Code Flow (interactive)
    # -------------------------------------------------------------------------

    def device_code_login(self, open_browser: bool = True) -> None:
        """Run the full device code flow interactively."""
        print(f"Starting Nous Portal login...")
        print(f"Portal: {self._portal_url}")

        verify = not self._insecure
        timeout = httpx.Timeout(15.0)

        with httpx.Client(timeout=timeout, headers={"Accept": "application/json"}, verify=verify) as client:
            # Step 1: Request device code
            resp = client.post(
                f"{self._portal_url}/api/oauth/device/code",
                data={
                    "client_id": self._client_id,
                    "scope": self._scope,
                },
            )
            resp.raise_for_status()
            device_data = resp.json()

            verification_url = device_data["verification_uri_complete"]
            user_code = device_data["user_code"]
            expires_in = int(device_data["expires_in"])
            interval = max(1, min(int(device_data["interval"]), POLL_INTERVAL_CAP))

            print(f"\n  Open: {verification_url}")
            print(f"  Code: {user_code}\n")

            if open_browser:
                try:
                    if webbrowser.open(verification_url):
                        print("  (Opened browser)")
                except Exception:
                    pass

            print(f"Waiting for approval (polling every {interval}s)...")

            # Step 2: Poll for token
            deadline = time.time() + expires_in
            current_interval = interval

            while time.time() < deadline:
                token_resp = client.post(
                    f"{self._portal_url}/api/oauth/token",
                    data={
                        "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                        "client_id": self._client_id,
                        "device_code": device_data["device_code"],
                    },
                )

                if token_resp.status_code == 200:
                    token_data = token_resp.json()
                    break

                try:
                    err = token_resp.json()
                except Exception:
                    token_resp.raise_for_status()

                err_code = err.get("error", "")
                if err_code == "authorization_pending":
                    time.sleep(current_interval)
                    continue
                if err_code == "slow_down":
                    current_interval = min(current_interval + 1, 30)
                    time.sleep(current_interval)
                    continue

                desc = err.get("error_description", "Auth error")
                raise RuntimeError(f"{err_code}: {desc}")
            else:
                raise TimeoutError("Device code expired")

            # Step 3: Store tokens
            now = datetime.now(timezone.utc)
            access_ttl = int(token_data.get("expires_in", 900))
    
            self._state.access_token = token_data["access_token"]
            self._state.refresh_token = token_data.get("refresh_token", "")
            self._state.token_type = token_data.get("token_type", "Bearer")
            self._state.scope = token_data.get("scope", self._scope)
            self._state.obtained_at = now.isoformat()
            self._state.expires_at = datetime.fromtimestamp(
                now.timestamp() + access_ttl, tz=timezone.utc
            ).isoformat()
            self._state.expires_in = access_ttl
    
            resolved_url = token_data.get("inference_base_url")
            if resolved_url:
                self._state.inference_base_url = resolved_url.rstrip("/")
                print(f"Inference URL: {self._state.inference_base_url}")
    
            # Step 4: Mint initial agent key
            print("Minting agent key...")
            self._mint_agent_key(client)
    
            self._save_state()
            print(f"✓ Logged in. State saved to {self._state_path}")
            print(f"  Agent key expires: {self._state.agent_key_expires_at}")

    # -------------------------------------------------------------------------
    # Token Operations
    # -------------------------------------------------------------------------

    def _refresh_access_token(self, client: httpx.Client) -> None:
        """Refresh the access token using the refresh token."""
        resp = client.post(
            f"{self._state.portal_base_url}/api/oauth/token",
            data={
                "grant_type": "refresh_token",
                "client_id": self._state.client_id,
                "refresh_token": self._state.refresh_token,
            },
        )
        resp.raise_for_status()
        data = resp.json()

        now = datetime.now(timezone.utc)
        access_ttl = int(data.get("expires_in", 900))

        self._state.access_token = data["access_token"]
        self._state.refresh_token = data.get("refresh_token", self._state.refresh_token)
        self._state.token_type = data.get("token_type", "Bearer")
        self._state.scope = data.get("scope", self._state.scope)
        self._state.obtained_at = now.isoformat()
        self._state.expires_at = datetime.fromtimestamp(
            now.timestamp() + access_ttl, tz=timezone.utc
        ).isoformat()
        self._state.expires_in = access_ttl

        new_url = data.get("inference_base_url")
        if new_url:
            self._state.inference_base_url = new_url.rstrip("/")

    def _mint_agent_key(self, client: httpx.Client) -> None:
        """Mint a short-lived inference API key from the access token."""
        resp = client.post(
            f"{self._state.portal_base_url}/api/oauth/agent-key",
            headers={"Authorization": f"Bearer {self._state.access_token}"},
            json={"min_ttl_seconds": AGENT_KEY_MIN_TTL},
        )
        resp.raise_for_status()
        data = resp.json()

        now = datetime.now(timezone.utc)
        self._state.agent_key = data["api_key"]
        self._state.agent_key_id = data.get("key_id", "")
        self._state.agent_key_expires_at = data.get("expires_at", "")
        self._state.agent_key_expires_in = data.get("expires_in", 0)
        self._state.agent_key_obtained_at = now.isoformat()

        new_url = data.get("inference_base_url")
        if new_url:
            self._state.inference_base_url = new_url.rstrip("/")

    def _ensure_valid_key(self) -> None:
        """Refresh tokens and mint agent key if needed."""
        with self._lock:
            if not self._state.access_token:
                raise RuntimeError(
                    "No Nous Portal credentials. Run with --login first."
                )

            # If agent key is still usable, skip token refresh entirely.
            if self._state.agent_key_usable and self._state.agent_key:
                return

            verify = not self._insecure
            timeout = httpx.Timeout(15.0)

            with httpx.Client(
                timeout=timeout,
                headers={"Accept": "application/json"},
                verify=verify,
            ) as client:
                # Refresh access token if expiring
                if self._state.access_expiring:
                    if not self._state.refresh_token:
                        raise RuntimeError(
                            "Access token expired and no refresh token. Re-login required."
                        )
                    logger.info("Refreshing access token...")
                    try:
                        self._refresh_access_token(client)
                        self._save_state()
                    except httpx.HTTPStatusError as exc:
                        logger.warning("Token refresh failed (%s), will try with existing agent key", exc)
                        # If we have a usable agent key, don't crash
                        if self._state.agent_key_usable and self._state.agent_key:
                            return
                        raise

                # Mint new agent key if expiring
                if not self._state.agent_key_usable:
                    logger.info("Minting new agent key...")
                    try:
                        self._mint_agent_key(client)
                    except httpx.HTTPStatusError:
                        # Access token may be stale — refresh and retry
                        self._refresh_access_token(client)
                        self._save_state()
                        self._mint_agent_key(client)
                    self._save_state()

    # -------------------------------------------------------------------------
    # Public API
    # -------------------------------------------------------------------------

    def get_api_key(self) -> str:
        """Return a valid Nous inference API key, refreshing if needed."""
        self._ensure_valid_key()
        return self._state.agent_key

    def get_inference_url(self) -> str:
        """Return the Nous inference API base URL."""
        return self._state.inference_base_url

    def get_status(self) -> Dict[str, Any]:
        """Return current auth status for display."""
        return {
            "logged_in": self._state.has_tokens,
            "portal_url": self._state.portal_base_url,
            "inference_url": self._state.inference_base_url,
            "access_expires_at": self._state.expires_at,
            "agent_key_expires_at": self._state.agent_key_expires_at,
            "has_agent_key": bool(self._state.agent_key),
        }

    def set_tokens_from_state_dict(self, state_dict: Dict[str, Any]) -> None:
        """Import tokens from a Nous Portal state dict (e.g. from auth.json)."""
        self._state = NousState.from_dict(state_dict)
        self._state.portal_base_url = (
            self._state.portal_base_url or self._portal_url
        )
        self._state.inference_base_url = (
            self._state.inference_base_url or self._inference_url
        )
        self._save_state()

"""GitHub App sign-in using the authorization code flow with PKCE."""
import base64
from dataclasses import dataclass
import hashlib
import json
import urllib.request
from urllib.parse import urlencode


@dataclass(frozen=True)
class GitHubLogin:
    client_id: str
    client_secret: str

    def authorize_url(self, callback, state, verifier):
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        return "https://github.com/login/oauth/authorize?" + urlencode({
            "client_id": self.client_id,
            "redirect_uri": callback,
            "state": state,
            "code_challenge": challenge.decode().rstrip("="),
            "code_challenge_method": "S256",
            "allow_signup": "false",
        })

    def exchange(self, callback, code, verifier):
        data = urlencode({
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "redirect_uri": callback,
            "code": code,
            "code_verifier": verifier,
        }).encode()
        request = urllib.request.Request("https://github.com/login/oauth/access_token", data=data, headers={
            "Accept": "application/json",
            "Content-Type": "application/x-www-form-urlencoded",
        })
        with urllib.request.urlopen(request, timeout=12) as response:
            result = json.load(response)
        if not isinstance(result, dict):
            raise ValueError("GitHub returned an invalid token response")
        token = result.get("access_token")
        lifetime = result.get("expires_in", 8 * 3600)
        if not isinstance(token, str) or not token.startswith("ghu_") or type(lifetime) is not int or lifetime <= 0:
            raise ValueError("GitHub did not issue a usable app user token")
        return token, min(lifetime, 8 * 3600)

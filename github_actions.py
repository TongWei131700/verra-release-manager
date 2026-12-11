"""Authenticate the GitHub Actions production workflow without persistent credentials."""
import base64
from functools import lru_cache
import json
import re
import time
from urllib.request import urlopen

import github_gate as gate

REPOSITORY = "TongWei131700/verra-voile-v2-frontend"
REPOSITORY_ID = "1475806332"
OWNER_ID = "57787971"
AUDIENCE = "verra-voile-2-production"
ISSUER = "https://token.actions.githubusercontent.com"
WORKFLOW = ".github/workflows/deploy.yml"


def decode_segment(segment):
    return base64.b64decode(segment + "=" * (-len(segment) % 4), altchars=b"-_", validate=True)


@lru_cache(maxsize=2)
def signing_keys(cache_window):
    with urlopen(ISSUER + "/.well-known/jwks", timeout=8) as response:
        return json.load(response)["keys"]


def verify_signature(header, message, signature):
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    key = next((key for key in signing_keys(int(time.time()) // 300)
                if key.get("kid") == header.get("kid") and key.get("kty") == "RSA"), None)
    if not key:
        raise ValueError("Unknown GitHub signing key")
    modulus = int.from_bytes(decode_segment(key["n"]), "big")
    exponent = int.from_bytes(decode_segment(key["e"]), "big")
    public_key = rsa.RSAPublicNumbers(exponent, modulus).public_key()
    try:
        public_key.verify(signature, message, padding.PKCS1v15(), hashes.SHA256())
    except InvalidSignature as error:
        raise ValueError("Invalid GitHub signature") from error


def identity(authorization):
    if len(authorization) > 8192 or not re.fullmatch(r"Bearer [A-Za-z0-9_.-]+", authorization):
        raise ValueError("Missing GitHub Actions identity")
    try:
        header_segment, payload_segment, signature = authorization[7:].split(".")
        header = json.loads(decode_segment(header_segment))
        claims = json.loads(decode_segment(payload_segment))
        if not isinstance(header, dict) or not isinstance(claims, dict):
            raise ValueError("Invalid GitHub Actions identity")
    except (ValueError, UnicodeError) as error:
        raise ValueError("Invalid GitHub Actions identity") from error

    expected = {
        "iss": ISSUER, "aud": AUDIENCE, "repository_id": REPOSITORY_ID,
        "repository_owner_id": OWNER_ID, "actor_id": OWNER_ID, "repository": REPOSITORY,
        "ref": "refs/heads/main", "event_name": "workflow_dispatch", "runner_environment": "github-hosted",
        "workflow_ref": f"{REPOSITORY}/{WORKFLOW}@refs/heads/main",
    }
    now = time.time()
    if (header.get("alg") != "RS256" or not isinstance(header.get("kid"), str)
            or any(claims.get(key) != value for key, value in expected.items())
            or any(type(claims.get(key)) is not int for key in ("iat", "nbf", "exp"))
            or not claims["iat"] <= now + 15 or not claims["nbf"] <= now + 15 < claims["exp"]
            or not 0 < claims["exp"] - claims["iat"] <= 600
            or not re.fullmatch(r"[0-9a-f]{40}", str(claims.get("sha", "")))
            or any(not re.fullmatch(r"[1-9][0-9]{0,19}", str(claims.get(key, "")))
                   for key in ("run_id", "run_attempt"))):
        raise ValueError("Untrusted GitHub Actions workflow")
    verify_signature(header, (header_segment + "." + payload_segment).encode(), decode_segment(signature))
    return str(claims["run_id"]), str(claims["run_attempt"]), claims["sha"]


def require_owner_run(run_id, attempt, sha):
    run = gate.api(f"/repos/{REPOSITORY}/actions/runs/{run_id}/attempts/{attempt}")
    actor = run.get("triggering_actor") or {}
    if (str(run.get("id")) != run_id or str(run.get("run_attempt")) != attempt
            or run.get("head_sha") != sha or run.get("head_branch") != "main"
            or run.get("event") != "workflow_dispatch" or str(actor.get("id")) != OWNER_ID):
        raise ValueError("只有仓库所有者可以手动发起生产部署")

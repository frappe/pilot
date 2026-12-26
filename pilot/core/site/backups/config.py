import json


def remove_pilot_token(config: bytes) -> bytes:
    """A backup's site config without the token that signs in to this host's Pilot."""
    values = json.loads(config)
    values.pop("pilot_auth_token", None)
    return json.dumps(values, indent=1).encode()

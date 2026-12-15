"""Print the local API token used by state-changing requests (G-22).

    cd backend
    .\\.venv\\Scripts\\python -m scripts.show_api_token

Paste the value into the frontend once (or send it as `X-Local-Token` from a script). The token is
created on first boot; this command only reads it.
"""
from __future__ import annotations

import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))


def main() -> int:
    from app.core import local_auth

    token = local_auth.get_token()
    print(f"token file: {local_auth.token_path()}")
    print(f"header    : X-Local-Token: {token}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

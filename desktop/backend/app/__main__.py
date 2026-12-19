"""Server entry point: run the FastAPI gateway programmatically.

Used by the Docker image (``python -m app``) and during development.
Configuration comes from the environment:

- ``CLOUD123_HOST``  — bind address (default 127.0.0.1; Docker sets 0.0.0.0
  inside the container and compose publishes it on 127.0.0.1 only)
- ``CLOUD123_PORT``  — listen port (default 8000)
- ``DATA_DIR``       — persistent data directory (default <repo>/data)
"""

from __future__ import annotations

import os


def main() -> None:
    import uvicorn

    from .main import app

    port = int(os.environ.get("CLOUD123_PORT") or "8000")
    host = os.environ.get("CLOUD123_HOST") or "127.0.0.1"
    uvicorn.run(app, host=host, port=port, log_level="info", access_log=False)


if __name__ == "__main__":
    main()

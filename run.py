"""
Entry point for running the DBA Operations Tool.

Usage:
    python run.py

In production, run behind gunicorn instead, e.g.:
    gunicorn -w 2 -b 0.0.0.0:8080 run:app
"""

import os

from dotenv import load_dotenv

# Load .env before importing app.config, since config reads os.environ at import time.
load_dotenv()

from app import create_app  # noqa: E402

app = create_app()

if __name__ == "__main__":
    port = int(os.environ.get("APP_PORT", 8080))
    debug = app.config.get("DEBUG", False)
    app.run(host="0.0.0.0", port=port, debug=debug)

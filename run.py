"""Drill console: Flask + SQLite, offline synthetic sample."""

import os

from app import create_app

app = create_app(os.environ.get("TOUPUP_DB") or None)

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), debug=False)

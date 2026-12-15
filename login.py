"""Kite login: the API key and secret from this folder's .env, and the daily access token.

This bot doesn't log in to Kite itself. Kite's redirect URL points at the 5-Min-Reversal page
(https://<your-server>.ts.net/kite/callback), which saves the day's token to one shared file
(KITE_TOKEN_FILE in .env). This bot re-reads that file, so a login done on the Reversal page is picked up
without a restart. File format, two lines: the IST date of the login (2026-11-07), then the access token.
"""
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

IST = timezone(timedelta(hours=5, minutes=30))


def read_env(path):
    values = {}
    try:
        lines = Path(path).read_text().splitlines()
    except FileNotFoundError:
        return values
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("'\"")
    return values


def env_value(env_file, key, default=""):
    """A setting from the environment (e.g. systemd), else from the .env file, else the default."""
    value = os.environ.get(key, "").strip() or read_env(env_file).get(key, "").strip()
    return value or default


def load_token(token_file):
    """Today's access token, or None if the file is missing or from an earlier day (dates in IST, as the
    Reversal page writes them; the server's clock may be on UTC)."""
    try:
        saved_date, token = Path(token_file).read_text().split()
    except (FileNotFoundError, PermissionError, ValueError):
        return None
    return token if saved_date == datetime.now(IST).date().isoformat() else None

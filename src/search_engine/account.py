"""Interactive password provisioning with the schema owner's connection."""

import argparse
import os
import warnings
from getpass import GetPassWarning, getpass

from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError

from search_engine.bootstrap import now
from search_engine.bootstrap.access import set_password
from search_engine.bootstrap.environment import settings


def main():
    parser = argparse.ArgumentParser(description="Create an account or rotate its password")
    parser.add_argument("username", help="Exact owner of the account")
    args = parser.parse_args()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", GetPassWarning)
            password = getpass("New password (12–1024 characters): ")
            if password != getpass("Repeat password: "):
                parser.error("Passwords do not match")
    except (EOFError, GetPassWarning):
        parser.error("A private interactive terminal is required")
    try:
        db = create_engine(settings(os.environ)["SEARCH_DATABASE_URL"], hide_parameters=True)
        try:
            set_password(db, args.username, password, now())
        finally:
            db.dispose()
    except (KeyError, ValueError, SQLAlchemyError, OSError):
        parser.error("Cannot set password. Check input, database and schema permissions.")
    print("Password set. Previous access tokens have been revoked.")


if __name__ == "__main__":
    main()

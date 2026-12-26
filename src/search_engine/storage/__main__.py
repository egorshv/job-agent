import os

from sqlalchemy import create_engine

from . import migrate

if __name__ == "__main__":
    migrate(create_engine(os.environ["SEARCH_DATABASE_URL"], hide_parameters=True))

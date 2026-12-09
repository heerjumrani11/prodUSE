import pandas as pd
import psycopg

DB_SETTINGS = {"host": "localhost", "dbname": "produse"}


def run_query(sql, params=None):
    """Run one SQL query and return the result as a pandas table."""
    with psycopg.connect(**DB_SETTINGS) as conn:
        cur = conn.execute(sql, params)
        columns = [col.name for col in cur.description]
        return pd.DataFrame(cur.fetchall(), columns=columns)
    
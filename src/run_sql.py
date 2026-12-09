import sys
from pathlib import Path

import pandas as pd
import psycopg

# Use the file you give it, or the default one.
sql_file = sys.argv[1] if len(sys.argv) > 1 else "src/verify_issues.sql"

# Split the file into separate checks at each "-- ###" line.
blocks = Path(sql_file).read_text().split("-- ###")[1:]

with psycopg.connect(host="localhost", dbname="produse") as conn:
    for block in blocks:
        title, _, query = block.partition("\n")
        print("=" * 60)
        print(title.strip())
        print("=" * 60)
        cur = conn.execute(query)
        columns = [col.name for col in cur.description]
        print(pd.DataFrame(cur.fetchall(), columns=columns).to_string(index=False))
        print()
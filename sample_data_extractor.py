# This code is helpful to get the sample data from the DB (i.e source data)
# sample_data_extractor.py

from sqlalchemy import text
from ddl_extractor import quote_identifier


# ==============================
# FETCH RECORD COUNTS
# ==============================
def get_actual_record_counts(engine, tables):
    """
    Fetch actual row count from each table.
    """
    counts = {}
    try:
        with engine.connect() as conn:
            for table in tables:
                query = text(f"SELECT COUNT(*) FROM {quote_identifier(table)}")
                result = conn.execute(query)
                counts[table] = result.scalar() or 0
    except Exception as e:
        print(f"Error fetching table counts: {str(e)}")
    return counts


# ==============================
# FETCH SAMPLE DATA
# ==============================
def get_sample_data(engine, tables, limit=5):
    """
    Fetch sample data (top N rows) from each table

    Args:
        engine : SQLAlchemy engine
        tables : list of table names
        limit  : number of rows per table

    Returns:
        dict -> {table_name: [rows]}
    """

    sample_data = {}

    try:
        with engine.connect() as conn:

            for table in tables:
                print(f"Fetching sample data for table: {table}")

                query = text(f"SELECT * FROM {quote_identifier(table)} LIMIT {limit}")
                result = conn.execute(query)

                # Convert rows to dict
                rows = [dict(row._mapping) for row in result]

                sample_data[table] = rows

    except Exception as e:
        print(f"Error fetching sample data: {str(e)}")
        raise

    return sample_data


def get_source_data(engine, tables):
    """
    Fetch full source data for each selected table so volumizer can
    copy the original dataset into the target before adding new rows.
    """
    source_data = {}

    try:
        with engine.connect() as conn:
            for table in tables:
                print(f"Fetching full source data for table: {table}")
                query = text(f"SELECT * FROM {quote_identifier(table)}")
                result = conn.execute(query)
                source_data[table] = [dict(row._mapping) for row in result]
    except Exception as e:
        print(f"Error fetching full source data: {str(e)}")
        raise

    return source_data

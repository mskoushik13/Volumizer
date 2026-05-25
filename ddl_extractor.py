# this code is helpfull to run a query in mysql and excute theat query in mysql and then it show all tables and there ddl commands 

# by ddl commands where llm try to understand the relation ship b/w the tables and identify the pK and foreignkey

from sqlalchemy import create_engine, text


# ==============================
# CREATE MYSQL CONNECTION
# ==============================


def quote_identifier(name: str) -> str:
    escaped = str(name).replace("`", "``")
    return f"`{escaped}`"

def create_mysql_engine(db_config):
    """
    Create MySQL engine dynamically
    """

    user = db_config.get("user")
    password = db_config.get("password")
    host = db_config.get("host")
    database = db_config.get("database")

    url = f"mysql+pymysql://{user}:{password}@{host}/{database}"

    return create_engine(url)


# ==============================
# FETCH DDL FOR TABLES
# ==============================
def get_table_ddls(engine, tables):
    """
    Fetch DDL using SHOW CREATE TABLE
    """

    ddl_map = {}

    try:
        with engine.connect() as conn:

            for table in tables:
                print(f"Fetching DDL for table: {table}")

                query = text(f"SHOW CREATE TABLE {quote_identifier(table)}")
                result = conn.execute(query).fetchone()

                if result:
                    ddl_map[table] = result[1]
                else:
                    ddl_map[table] = "DDL not found"

    except Exception as e:
        print(f"Error while fetching DDL: {str(e)}")
        raise

    return ddl_map

"""One transaction per write, with clear errors and no blind automatic retries."""
from contextlib import contextmanager
from pymysql import MySQLError


class DatabaseBusyError(Exception):
    """The transaction was rolled back; the user may safely retry."""


class DatabaseResultUnknownError(Exception):
    """A connection/commit error means the user must check the saved result first."""


@contextmanager
def transaction(connect):
    """Close connections and roll back failed writes, including lock timeouts."""
    with connect() as connection:
        try:
            with connection.cursor() as cursor:
                yield connection, cursor
        except Exception as error:
            # Rollback itself may fail after a disconnect. Keep the original error.
            try:
                connection.rollback()
            except MySQLError:
                pass
            if isinstance(error, MySQLError):
                error_code = error.args[0] if error.args else None
                if error_code in (1205, 1213):
                    raise DatabaseBusyError(
                        "The database was busy. No changes were saved. Please try again."
                    ) from error
                raise DatabaseResultUnknownError(
                    "Could not confirm the result. Refresh your loans or records before retrying."
                ) from error
            raise

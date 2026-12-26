"""Spark SQL in marimo's SQL cells.

Usage, in a Python cell:

    from _nexus_spark_sql import get_spark_sql
    spark_sql = get_spark_sql()

Then add a SQL cell and choose `spark_sql` as its engine. The result is a
Spark DataFrame: nothing leaves the cluster until it is displayed or collected.

Why not `ibis.pyspark.connect(spark)`, which marimo supports by itself? Both
measured with marimo 0.23.4 and ibis 10.5.0:

- Ibis wraps every query in a subquery. SELECT works; SHOW TABLES, DESCRIBE,
  CREATE and INSERT fail with "object has no attribute 'subquery'".
- marimo then loads the whole result into this container as a Polars frame.

marimo offers an object as an engine when it is an Ibis SQL backend, and runs a
cell by calling that backend's `sql()`. So this class is one, and hands the text
to Spark unchanged. Ibis still lists the tables for marimo's data source panel.
"""
from __future__ import annotations

import warnings
from typing import Any, Optional

from _nexus_spark import get_spark

with warnings.catch_warnings():
    # Ibis defines pandas UDFs in a style PySpark calls outdated, which prints
    # a warning into the first cell that has nothing to do with the notebook.
    warnings.simplefilter("ignore", UserWarning)
    from ibis.backends.pyspark import Backend


class SparkSQL(Backend):
    """An Ibis backend whose `sql()` answers with a Spark DataFrame."""

    def do_connect(self, session: Any) -> None:
        # Ibis's own version also changes settings of the shared session, among
        # them the time zone, which it sets to UTC.
        self._mode = "batch"
        self._session = session

    def sql(self, query: str, **_: Any) -> Any:
        frame = self._session.sql(query)
        # marimo converts a result to the notebook's SQL output format. Its
        # default asks for Polars; keep the Spark DataFrame there. Only the
        # explicit choice of Pandas loads the rows.
        frame.to_polars = lambda: frame
        frame.to_pandas = frame.toPandas
        return frame


_engine: Optional[SparkSQL] = None


def get_spark_sql() -> SparkSQL:
    """Return the engine for SQL cells, on the session that get_spark() returns."""
    global _engine
    session = get_spark()
    if _engine is None or _engine._session is not session:
        _engine = SparkSQL()
        _engine.do_connect(session)
    return _engine

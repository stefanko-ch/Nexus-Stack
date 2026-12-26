"""Spark SQL in marimo's SQL cells.

Needs the Spark stack. Coming from Databricks: a SQL cell with the engine
`spark_sql` is what a %sql cell is there.
"""

import marimo

__generated_with = "0.23.4"
app = marimo.App(width="medium")


@app.cell
def _():
    import marimo as mo
    return (mo,)


@app.cell
def _(mo):
    mo.md(
        r"""
        # Spark SQL in SQL cells

        A marimo notebook has two kinds of cells, **Python** and **SQL**. Each SQL
        cell has an **engine**, chosen in the cell's footer. By default that is
        DuckDB, which runs inside this container. This notebook adds a second one,
        `spark_sql`, which runs the query on the Spark cluster.

        | Databricks | here |
        |---|---|
        | `%sql` cell | SQL cell with the engine `spark_sql` |
        | `%python` cell | Python cell |
        | `_sqldf` | the name you give the cell's result |
        | `display(df)` | `df` on the last line of a cell |

        **To add one yourself:** click **SQL** at the end of the notebook, then pick
        `spark_sql` in the cell's engine menu. It is there once the next cell has run.
        """
    )
    return


@app.cell
def _():
    from _nexus_spark import get_spark
    from _nexus_spark_sql import get_spark_sql

    spark = get_spark()
    spark_sql = get_spark_sql()
    return spark, spark_sql


@app.cell
def _(mo):
    mo.md(
        r"""
        ## 1. From Python to SQL

        SQL sees tables and views, not Python variables. So register the DataFrame
        as a temporary view, and keep the view's **name in a variable**.

        marimo re-runs a cell when a variable it uses changes. A view name that is
        only written inside the SQL text is invisible to it: the SQL cell would keep
        its old result after the Python cell changed the data. With
        `{employees_view}` in the query, marimo knows that the two belong together.
        """
    )
    return


@app.cell
def _(spark):
    employees = spark.createDataFrame(
        [
            ("Alice", "Engineering", 85000),
            ("Bob", "Marketing", 72000),
            ("Charlie", "Engineering", 92000),
            ("Diana", "Marketing", 68000),
            ("Eve", "Engineering", 95000),
            ("Frank", "Sales", 78000),
        ],
        ["name", "department", "salary"],
    )
    employees_view = "employees"
    employees.createOrReplaceTempView(employees_view)
    return (employees_view,)


@app.cell
def _(employees_view, mo, spark_sql):
    by_department = mo.sql(
        f"""
        SELECT department,
               count(*)            AS employees,
               round(avg(salary))  AS average_salary
        FROM {employees_view}
        GROUP BY department
        ORDER BY average_salary DESC
        """,
        engine=spark_sql,
    )
    return (by_department,)


@app.cell
def _(mo):
    mo.md(
        r"""
        ## 2. From SQL back to Python

        `by_department` is a **Spark DataFrame**. The query has not collected
        anything: the table above shows the first rows only, and the next cell keeps
        computing on the cluster.
        """
    )
    return


@app.cell
def _(by_department):
    by_department.filter(by_department.average_salary > 75000)
    return


@app.cell
def _(mo):
    mo.md(
        r"""
        ## 3. A query that follows a control

        Any Python value can go into the query the same way. Move the slider, and
        the SQL cell runs again.
        """
    )
    return


@app.cell
def _(mo):
    minimum = mo.ui.slider(
        60000, 100000, step=5000, value=75000, label="Minimum salary", show_value=True
    )
    minimum
    return (minimum,)


@app.cell
def _(employees_view, minimum, mo, spark_sql):
    _df = mo.sql(
        f"""
        SELECT name, department, salary
        FROM {employees_view}
        WHERE salary >= {minimum.value}
        ORDER BY salary DESC
        """,
        engine=spark_sql,
    )
    return


@app.cell
def _(mo):
    mo.md(
        r"""
        ## 4. More than SELECT

        The text goes to Spark unchanged, so every Spark SQL statement works:
        `SHOW TABLES`, `DESCRIBE`, `EXPLAIN`, `CREATE TABLE`, `INSERT`. One statement
        per cell.
        """
    )
    return


@app.cell
def _(employees_view, mo, spark_sql):
    _df = mo.sql(
        f"""
        DESCRIBE {employees_view}
        """,
        engine=spark_sql,
    )
    return


@app.cell
def _(mo):
    mo.md(
        r"""
        ## 5. Good to know

        - **A result is a query, not a copy.** Spark runs it again whenever you use
          or display it. If a later cell drops the table, the earlier result fails.
        - **Large results:** `.toPandas()` and `.collect()` load every row into this
          notebook's container, which has 1 GiB of memory. Aggregate or `LIMIT` first.
        - **Temporary views** belong to this notebook's Spark session. Another
          notebook does not see them.
        - **A long query** keeps running on the cluster after marimo's Stop button.
          `Getting_Started_PySpark.py` explains how to end it.
        """
    )
    return


if __name__ == "__main__":
    app.run()

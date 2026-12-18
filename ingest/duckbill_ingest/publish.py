"""Publish a locally built warehouse as one DuckDB file in S3, for the web app.

dbt builds and tests in a local file, so only a green build is published.
`export` copies the published schemas' tables into a clean file (no views: they
name the catalog they were built in, and no dbt bookkeeping), and `publish`
uploads it in place of the previous build. S3 replaces an object atomically, so
readers download the previous build or this one, never a mix.

A build that passes its tests can still be wrong. Raw is append-only and silver
keeps one row per transaction ever seen, so `silver_transactions` can only grow:
a build with fewer rows than the published one has lost history (a model change
filtered rows out, or raw went missing) and is refused unless `allow_shrink`.
The published object carries its row count as metadata, and the upload is
conditional on the object being the one that count was read from, so a publish
that lands in between makes this one fail instead of slipping past the check.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlparse

import duckdb
from botocore.exceptions import ClientError

log = logging.getLogger("duckbill")

SCHEMAS = ("ref", "silver", "enrich", "gold")
NEVER_SHRINKS = ("silver", "silver_transactions")
# S3 user metadata (x-amz-meta-*) holding the published file's NEVER_SHRINKS row count.
ROWS_METADATA = "silver-transactions-rows"


class Published(NamedTuple):
    tables: list[str]  # as `schema.table`
    size_bytes: int


def _tables(con: duckdb.DuckDBPyConnection, catalog: str) -> set[tuple[str, str]]:
    rows = con.execute(
        """
        select schema_name, table_name from duckdb_tables()
        where database_name = ? and schema_name in (select unnest(?))
        """,
        [catalog, list(SCHEMAS)],
    ).fetchall()
    return {(schema, table) for schema, table in rows}


def export(warehouse: Path, out: Path) -> tuple[list[str], int]:
    """Write `warehouse`'s tables in SCHEMAS into a new DuckDB file at `out`.

    Returns the tables written, as `schema.table`, and the NEVER_SHRINKS row
    count (0 if the build has no such table).
    """
    out.unlink(missing_ok=True)
    con = duckdb.connect(str(out))
    try:
        con.execute(f"attach '{warehouse}' as build (read_only)")
        tables = _tables(con, "build")
        if not tables:
            raise RuntimeError(f"{warehouse} has no tables in {SCHEMAS}; refusing to publish")
        for schema in sorted({schema for schema, _ in tables}):
            con.execute(f'create schema "{schema}"')
        for schema, table in sorted(tables):
            con.execute(f'create table "{schema}"."{table}" as from build."{schema}"."{table}"')
        rows = 0
        if NEVER_SHRINKS in tables:
            schema, table = NEVER_SHRINKS
            [(rows,)] = con.execute(f'select count(*) from "{schema}"."{table}"').fetchall()
        con.execute("detach build")
        con.execute("checkpoint")
    finally:
        con.close()
    return [f"{schema}.{table}" for schema, table in sorted(tables)], rows


def _split(uri: str) -> tuple[str, str]:
    parsed = urlparse(uri)
    if parsed.scheme != "s3" or not parsed.netloc or not parsed.path.strip("/"):
        raise ValueError(f"expected s3://bucket/key, got {uri!r}")
    return parsed.netloc, parsed.path.lstrip("/")


def publish(
    warehouse: Path, target: str, s3: Any = None, *, allow_shrink: bool = False
) -> Published:
    """Replace the file at `target` (s3://bucket/key) with `warehouse`'s published tables.

    Raises if `silver_transactions` would lose rows, unless `allow_shrink`, and
    if another publish replaced the file while this one ran.
    """
    if s3 is None:
        import boto3

        s3 = boto3.client("s3")
    bucket, key = _split(target)
    out = warehouse.with_name("published.duckdb")
    try:
        tables, rows = export(warehouse, out)
        try:
            current = s3.head_object(Bucket=bucket, Key=key)
        except ClientError as err:
            if err.response["Error"]["Code"] not in ("404", "NoSuchKey"):
                raise
            current = None

        if current is None:
            condition = {"IfNoneMatch": "*"}  # the first publish
        else:
            before = int(current["Metadata"].get(ROWS_METADATA, 0))
            if rows < before and not allow_shrink:
                raise RuntimeError(
                    f"{'.'.join(NEVER_SHRINKS)} would shrink from {before} to {rows} rows; "
                    "refusing to publish. If that's intended, publish with allow_shrink."
                )
            condition = {"IfMatch": current["ETag"]}

        size = out.stat().st_size
        try:
            with out.open("rb") as body:
                s3.put_object(
                    Bucket=bucket,
                    Key=key,
                    Body=body,
                    Metadata={ROWS_METADATA: str(rows)},
                    **condition,
                )
        except ClientError as err:
            if err.response["Error"]["Code"] in (
                "PreconditionFailed",
                "ConditionalRequestConflict",
            ):
                raise RuntimeError(
                    "another publish replaced the file while this one ran; nothing published"
                ) from err
            raise
    finally:
        out.unlink(missing_ok=True)
    log.info("published %d tables (%d bytes) to %s", len(tables), size, target)
    return Published(tables, size)

import boto3
import duckdb
import pytest
from duckbill_ingest.publish import ROWS_METADATA, publish
from moto import mock_aws

BUCKET = "duckbill-published-test"
TARGET = f"s3://{BUCKET}/warehouse.duckdb"


@pytest.fixture
def s3(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "eu-west-2")
    with mock_aws():
        client = boto3.client("s3")
        client.create_bucket(
            Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": "eu-west-2"}
        )
        yield client


def _warehouse(path, transactions):
    con = duckdb.connect(str(path))
    con.execute("create schema silver")
    con.execute("create table silver.silver_transactions as from range(?)", [transactions])
    con.close()
    return path


def _download(s3, tmp_path):
    path = tmp_path / "downloaded.duckdb"
    s3.download_file(BUCKET, "warehouse.duckdb", str(path))
    return duckdb.connect(str(path), read_only=True)


def test_publish_uploads_only_the_published_schemas_tables(s3, tmp_path):
    warehouse = _warehouse(tmp_path / "warehouse.duckdb", 3)
    con = duckdb.connect(str(warehouse))
    con.execute("create schema gold")
    con.execute("create table gold.gold_build_info as select 'b1' as build_id")
    con.execute("create view gold.a_view as from gold.gold_build_info")
    con.execute("create table main.not_ours as select 1 as x")
    con.close()

    published = publish(warehouse, TARGET, s3)

    assert published.tables == ["gold.gold_build_info", "silver.silver_transactions"]
    con = _download(s3, tmp_path)
    tables = con.execute("select schema_name, table_name from duckdb_tables() order by 1, 2")
    assert tables.fetchall() == [("gold", "gold_build_info"), ("silver", "silver_transactions")]
    assert con.execute("select count(*) from duckdb_views() where not internal").fetchone() == (0,)
    head = s3.head_object(Bucket=BUCKET, Key="warehouse.duckdb")
    assert head["Metadata"] == {ROWS_METADATA: "3"}
    assert head["ContentLength"] == published.size_bytes
    assert not (tmp_path / "published.duckdb").exists()


def test_publish_refuses_an_empty_warehouse(s3, tmp_path):
    duckdb.connect(str(tmp_path / "empty.duckdb")).close()
    with pytest.raises(RuntimeError, match="refusing"):
        publish(tmp_path / "empty.duckdb", TARGET, s3)


def test_publish_refuses_to_lose_transactions_unless_allowed(s3, tmp_path):
    publish(_warehouse(tmp_path / "first.duckdb", 3), TARGET, s3)

    smaller = _warehouse(tmp_path / "smaller.duckdb", 2)
    with pytest.raises(RuntimeError, match="shrink from 3 to 2"):
        publish(smaller, TARGET, s3)
    publish(smaller, TARGET, s3, allow_shrink=True)

    con = _download(s3, tmp_path)
    assert con.execute("select count(*) from silver.silver_transactions").fetchone() == (2,)


def test_publish_fails_if_another_publish_lands_first(s3, tmp_path):
    publish(_warehouse(tmp_path / "first.duckdb", 3), TARGET, s3)

    # Another build lands between this publish reading the file and uploading.
    head = s3.head_object

    def head_then_race(**kwargs):
        current = head(**kwargs)
        s3.put_object(Bucket=BUCKET, Key="warehouse.duckdb", Body=b"other")
        return current

    s3.head_object = head_then_race
    with pytest.raises(RuntimeError, match="another publish"):
        publish(_warehouse(tmp_path / "second.duckdb", 4), TARGET, s3)

import { existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { DuckDBInstance, type DuckDBValue } from "@duckdb/node-api";
import { publishedWarehouse, s3Store } from "./published.ts";

const repoRoot = fileURLToPath(new URL("../../..", import.meta.url));

const envFile = resolve(repoRoot, ".env");
if (existsSync(envFile)) process.loadEnvFile(envFile);

export const dataDir = resolve(repoRoot, process.env.DUCKBILL_DATA_DIR ?? "./data");

// The database the API reads: a local DuckDB file (default: the data dir's
// warehouse), or the file the dbt function publishes to S3
// (`s3://bucket/warehouse.duckdb`), which is how production reads it. S3
// credentials come from the AWS SDK's usual environment variables.
export const warehouse = process.env.DUCKBILL_WAREHOUSE || resolve(dataDir, "warehouse.duckdb");
export const isPublished = warehouse.startsWith("s3://");

export class WarehouseUnavailable extends Error {}

const published = isPublished
  ? publishedWarehouse(s3Store(warehouse), resolve(tmpdir(), "duckbill-published"))
  : null;

function unavailable(cause: unknown): never {
  throw new WarehouseUnavailable(`Can't load the published warehouse: ${String(cause)}`);
}

/**
 * Local file: DuckDB allows one writer or many readers per file, so the file is
 * opened read-only per request and closed straight after; holding it open would
 * block `duckbill transform` from rebuilding the tables.
 */
async function local(): Promise<DuckDBInstance> {
  if (!existsSync(warehouse)) {
    throw new WarehouseUnavailable(`No warehouse at ${warehouse}`);
  }
  try {
    return await DuckDBInstance.create(warehouse, { access_mode: "READ_ONLY" });
  } catch (cause) {
    throw new WarehouseUnavailable(`Warehouse is locked or unreadable: ${String(cause)}`);
  }
}

/** Run a read-only query against the warehouse. */
export async function query<T>(
  sql: string,
  params: Record<string, DuckDBValue> = {},
): Promise<T[]> {
  const instance = published ? await published.instance().catch(unavailable) : await local();
  const connection = await instance.connect();
  try {
    const reader = await connection.runAndReadAll(sql, params);
    return reader.getRowObjectsJS() as T[];
  } finally {
    connection.closeSync();
    if (!published) instance.closeSync();
  }
}

/**
 * The id of the dbt build being served, or null for a warehouse without one.
 * For the published file, this is when a new version is downloaded.
 */
export async function currentBuildId(): Promise<string | null> {
  if (published) await published.sync().catch(unavailable);
  try {
    const [row] = await query<{ id: string }>(`select build_id as "id" from gold.gold_build_info`);
    return row?.id ?? null;
  } catch (err) {
    if (err instanceof WarehouseUnavailable) throw err;
    return null; // built before gold_build_info existed
  }
}

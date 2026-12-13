import { createWriteStream } from "node:fs";
import { mkdir, rm } from "node:fs/promises";
import { join } from "node:path";
import { Readable } from "node:stream";
import { pipeline } from "node:stream/promises";
import { GetObjectCommand, HeadObjectCommand, S3Client } from "@aws-sdk/client-s3";
import { DuckDBInstance } from "@duckdb/node-api";

/** Where the published file lives: its current ETag, and a download of one version. */
export interface PublishedStore {
  etag(): Promise<string>;
  download(etag: string, path: string): Promise<void>;
}

/** The S3 object the dbt function publishes (s3://bucket/key), read with the SDK's default credentials. */
export function s3Store(uri: string, client = new S3Client({})): PublishedStore {
  const match = /^s3:\/\/([^/]+)\/(.+)$/.exec(uri);
  if (!match) throw new Error(`Expected s3://bucket/key, got ${uri}`);
  const [, Bucket, Key] = match;
  return {
    async etag() {
      const head = await client.send(new HeadObjectCommand({ Bucket, Key }));
      return head.ETag!;
    },
    async download(etag, path) {
      // IfMatch: a publish landing mid-check makes this fail rather than mix versions up.
      const object = await client.send(new GetObjectCommand({ Bucket, Key, IfMatch: etag }));
      await pipeline(object.Body as Readable, createWriteStream(path));
    },
  };
}

interface Version {
  etag: string;
  path: string;
  instance: DuckDBInstance;
}

/**
 * The published warehouse, downloaded to `dir` and opened read-only. `sync()`
 * checks the store's ETag and downloads a new version when it changed; the
 * API's build cache calls it at most once per check interval. `instance()`
 * returns the current version without checking, syncing only before the first.
 *
 * A replaced version stays open until the next one arrives, so queries still
 * running on it finish; then it's closed and its file deleted. A failed check
 * keeps serving the current version, and only fails before the first.
 */
export function publishedWarehouse(
  store: PublishedStore,
  dir: string,
  open = (path: string) => DuckDBInstance.create(path, { access_mode: "READ_ONLY" }),
) {
  let current: Version | null = null;
  let previous: Version | null = null;
  let syncing: Promise<DuckDBInstance> | null = null;
  let downloads = 0;

  async function update(): Promise<DuckDBInstance> {
    const etag = await store.etag();
    if (current?.etag === etag) return current.instance;
    if (downloads === 0) await rm(dir, { recursive: true, force: true });
    await mkdir(dir, { recursive: true });
    const path = join(dir, `warehouse-${++downloads}.duckdb`);
    try {
      await store.download(etag, path);
      const instance = await open(path);
      if (previous) {
        previous.instance.closeSync();
        await rm(previous.path, { force: true });
      }
      previous = current;
      current = { etag, path, instance };
      return instance;
    } catch (err) {
      await rm(path, { force: true });
      throw err;
    }
  }

  function sync(): Promise<DuckDBInstance> {
    // One check at a time: concurrent requests share it.
    syncing ??= update()
      .catch((err: unknown) => {
        if (!current) throw err;
        console.warn(`Kept the current warehouse; checking for a new one failed: ${String(err)}`);
        return current.instance;
      })
      .finally(() => (syncing = null));
    return syncing;
  }

  return {
    sync,
    instance: (): Promise<DuckDBInstance> => (current ? Promise.resolve(current.instance) : sync()),
  };
}

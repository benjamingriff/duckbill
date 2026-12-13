import assert from "node:assert/strict";
import { existsSync, mkdtempSync, readdirSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import type { DuckDBInstance } from "@duckdb/node-api";
import { publishedWarehouse } from "./published.ts";

// A store whose file is just its ETag, and instances that record their path.
function setup() {
  const state = { etag: "e1", downloads: 0, fail: false, closed: [] as string[] };
  const dir = join(mkdtempSync(join(tmpdir(), "published-test-")), "files");
  const store = {
    etag: async () => {
      if (state.fail) throw new Error("S3 is down");
      return state.etag;
    },
    download: async (etag: string, path: string) => {
      state.downloads++;
      writeFileSync(path, etag);
    },
  };
  const open = async (path: string) =>
    ({ path, closeSync: () => state.closed.push(path) }) as unknown as DuckDBInstance;
  const warehouse = publishedWarehouse(store, dir, open);
  const pathOf = async (instance: Promise<DuckDBInstance>) =>
    ((await instance) as unknown as { path: string }).path;
  return { state, dir, warehouse, pathOf };
}

test("downloads only when the ETag changes", async () => {
  const { state, warehouse, pathOf } = setup();
  const first = await pathOf(warehouse.sync());
  assert.equal(await pathOf(warehouse.sync()), first);
  assert.equal(state.downloads, 1);

  state.etag = "e2";
  const second = await pathOf(warehouse.sync());
  assert.notEqual(second, first);
  assert.equal(await pathOf(warehouse.instance()), second);
  assert.equal(state.downloads, 2);
});

test("keeps the replaced version open until the next one, then deletes it", async () => {
  const { state, dir, warehouse, pathOf } = setup();
  const first = await pathOf(warehouse.sync());
  state.etag = "e2";
  await warehouse.sync();
  assert.deepEqual(state.closed, [], "queries may still be running on the first");
  state.etag = "e3";
  await warehouse.sync();
  assert.deepEqual(state.closed, [first]);
  assert.equal(existsSync(first), false);
  assert.equal(readdirSync(dir).length, 2);
});

test("a failed check keeps serving the current version, and fails only before the first", async () => {
  const { state, warehouse, pathOf } = setup();
  state.fail = true;
  await assert.rejects(warehouse.instance(), /S3 is down/);

  state.fail = false;
  const first = await pathOf(warehouse.instance());
  state.fail = true;
  assert.equal(await pathOf(warehouse.sync()), first);
});

test("concurrent checks share one download", async () => {
  const { state, warehouse } = setup();
  await Promise.all([warehouse.sync(), warehouse.sync(), warehouse.instance()]);
  assert.equal(state.downloads, 1);
});

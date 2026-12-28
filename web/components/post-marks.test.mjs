import test from "node:test";
import assert from "node:assert/strict";
import { createPostMarks } from "./post-marks.mjs";

function setup() {
  const requests = [],
    commits = [];
  const store = createPostMarks(
    (id, values) =>
      new Promise((resolve, reject) =>
        requests.push({ id, values, resolve, reject }),
      ),
    (id, values) => commits.push([id, values]),
  );
  const subscribe = () => store.subscribe("1", () => {});
  const click = (key = "liked", id = "1") => store.toggle(id, key, false);
  const read = () => store.read("1");
  return { store, requests, commits, click, read, subscribe };
}

const settle = () => new Promise((resolve) => setImmediate(resolve));

test("one write per field at a time, independent posts, coalesced latest intent", async () => {
  const { store, requests, commits, click, read, subscribe } = setup();
  const leave = subscribe();
  click();
  click();
  click();
  click();
  assert.equal(read().values.liked, false);
  click("bookmarked");
  click("liked", "2");
  assert.equal(requests.length, 3);
  requests[1].resolve({ liked: true, bookmarked: true });
  requests[0].resolve();
  await settle();
  assert.deepEqual(read().values, { liked: false, bookmarked: true });
  assert.deepEqual(commits, [["1", { bookmarked: true }]]);
  assert.deepEqual(requests[3].values, { liked: false });
  requests[3].resolve();
  requests[2].resolve();
  await settle();
  assert.deepEqual(commits.slice(1), [
    ["1", { liked: false }],
    ["2", { liked: true }],
  ]);
  leave();
  assert.equal(store.read("1"), null);
});

test("a stale failure cannot undo the new choice, a final failure restores the last acknowledgement", async () => {
  const { requests, commits, click, read, subscribe } = setup();
  const leave = subscribe();
  click();
  click();
  requests[0].reject(new Error("first failed"));
  await settle();
  assert.equal(read().values.liked, false);
  assert.equal(read().error, "");
  requests[1].resolve();
  await settle();
  click();
  click();
  requests[2].resolve();
  await settle();
  requests[3].reject(new Error("save failed"));
  await settle();
  assert.equal(read().values.liked, true);
  assert.equal(read().error, "save failed");
  assert.deepEqual(commits.at(-1), ["1", { liked: true }]);
  leave();
});

test("a remounted viewer inherits pending changes, and an odd burst needs only one write", async () => {
  const { requests, commits, click, read, subscribe } = setup();
  const leave = subscribe();
  click();
  leave();
  const leaveAgain = subscribe();
  assert.equal(read().values.liked, true);
  click();
  click();
  requests[0].resolve();
  await settle();
  assert.equal(requests.length, 1);
  assert.deepEqual(commits, [["1", { liked: true }]]);
  leaveAgain();
  assert.equal(read(), null);
});

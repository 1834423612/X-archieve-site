import assert from "node:assert/strict";
import test from "node:test";
import { authorOrder } from "./author-order.mjs";

const list = [
  { id: "1", name: "Zoë", handle: "alice", count: 8 },
  { id: "2", name: "小岛", handle: "bob", count: 5 },
  { id: "3", name: "Ａlex 10", handle: "c" },
  { id: "4", name: "alex 2", handle: "z" },
  { id: "5", name: "  ", handle: "d" },
  { id: "6", name: "🍑 Émile", handle: "f" },
  { id: "7", name: "李子", handle: "g" },
  { id: "8", name: "233", handle: "h" },
];

test("昵称决定目录和快查分组，重音、中文和数字使用相同的排序依据", () => {
  const { letters, groups } = authorOrder(list, "az", {});
  assert.deepEqual(letters, ["A", "D", "E", "L", "X", "Z", "#"]);
  assert.deepEqual(groups.get("A").map(a => a.id), ["4", "3"]);
  const reverse = authorOrder(list, "za", {});
  assert.deepEqual(reverse.letters, ["Z", "X", "L", "E", "D", "A", "#"]);
  assert.deepEqual(reverse.groups.get("A").map(a => a.id), ["3", "4"]);
});

test("备注只改变本人的昵称分组，帖数模式保持降序", () => {
  const notes = { 1: "陈老师" };
  assert.equal(authorOrder(list, "az", notes).groups.get("C")[0], list[0]);
  assert.equal(authorOrder(list, "az", {}).groups.get("Z")[0], list[0]);
  const { letters, groups } = authorOrder(list, "posts", notes);
  assert.deepEqual(letters, [""]);
  assert.deepEqual(groups.get("").slice(0, 2), list.slice(0, 2));
});

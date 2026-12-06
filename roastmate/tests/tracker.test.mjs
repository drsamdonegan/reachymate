// Run with: node --test roastmate/tests/
import assert from "node:assert/strict";
import { test } from "node:test";

import { PersonTracker, iou, targetScore } from "../static/tracker.js";

const FRAME = 1000 / 30;
const box = (cx, cy, w, h) => ({ x: cx - w / 2, y: cy - h / 2, w, h, score: 0.9 });

/** Drive the tracker with a function of time that returns detections. */
function run(tracker, fromMs, toMs, detectionsAt) {
  let snap = null;
  for (let t = fromMs; t < toMs; t += FRAME) snap = tracker.update(detectionsAt(t), t);
  return snap;
}

test("iou of identical and disjoint boxes", () => {
  assert.ok(Math.abs(iou(box(0.5, 0.5, 0.2, 0.2), box(0.5, 0.5, 0.2, 0.2)) - 1) < 1e-9);
  assert.equal(iou(box(0.2, 0.5, 0.2, 0.2), box(0.8, 0.5, 0.2, 0.2)), 0);
});

test("central person scores above an equally sized person at the edge", () => {
  assert.ok(targetScore(box(0.5, 0.5, 0.2, 0.6)) > targetScore(box(0.12, 0.5, 0.2, 0.6)));
});

test("picks the central, closest person and confirms tracks for everyone", () => {
  const tracker = new PersonTracker();
  const snap = run(tracker, 0, 1000, () => [
    box(0.5, 0.55, 0.3, 0.8), // close and central
    box(0.15, 0.5, 0.12, 0.4), // further away, off to the side
    box(0.85, 0.5, 0.1, 0.35),
  ]);
  assert.equal(snap.tracks.length, 3);
  const target = snap.tracks.find((t) => t.isTarget);
  assert.ok(target, "a target is selected");
  assert.ok(Math.abs(target.box.x + target.box.w / 2 - 0.5) < 0.02);
});

test("a single-frame false positive is never drawn", () => {
  const tracker = new PersonTracker();
  const snap = run(tracker, 0, 500, (t) =>
    Math.abs(t - 200) < FRAME / 2 ? [box(0.5, 0.5, 0.3, 0.8), box(0.1, 0.1, 0.1, 0.1)] : [box(0.5, 0.5, 0.3, 0.8)],
  );
  assert.equal(snap.tracks.length, 1);
});

test("target does not switch when a bigger person later stands nearer the centre", () => {
  const tracker = new PersonTracker();
  const first = run(tracker, 0, 1000, () => [box(0.45, 0.55, 0.22, 0.6)]);
  const id = first.targetId;
  const snap = run(tracker, 1000, 4000, () => [box(0.45, 0.55, 0.22, 0.6), box(0.7, 0.55, 0.34, 0.9)]);
  assert.equal(snap.targetId, id);
});

test("target survives someone walking in front of them", () => {
  const tracker = new PersonTracker();
  const target = box(0.5, 0.55, 0.24, 0.7);
  const first = run(tracker, 0, 1000, () => [target]);
  const id = first.targetId;

  // A closer (bigger) passer-by crosses left → right over 2 s. While they
  // overlap the target, the detector only reports the passer-by.
  const snap = run(tracker, 1000, 3000, (t) => {
    const px = -0.2 + ((t - 1000) / 2000) * 1.4;
    const walker = box(px, 0.6, 0.34, 0.95);
    const hidden = Math.abs(px - 0.5) < 0.2;
    return hidden ? [walker] : [target, walker];
  });
  assert.equal(snap.targetId, id, "lock stays on the original person");
  const locked = snap.tracks.find((t) => t.isTarget);
  assert.equal(locked.lost, false);
  assert.ok(Math.abs(locked.box.x + locked.box.w / 2 - 0.5) < 0.03, "and is back on their position");
});

test("target survives a short detector dropout", () => {
  const tracker = new PersonTracker();
  const first = run(tracker, 0, 1000, () => [box(0.5, 0.5, 0.25, 0.7)]);
  const during = run(tracker, 1000, 2000, () => []);
  assert.equal(during.targetId, first.targetId);
  assert.equal(during.tracks.find((t) => t.isTarget).lost, true);
  const after = run(tracker, 2000, 2300, () => [box(0.52, 0.5, 0.25, 0.7)]);
  assert.equal(after.targetId, first.targetId);
  assert.equal(after.tracks.find((t) => t.isTarget).lost, false);
});

test("re-picks only after the target has been gone for holdMs", () => {
  const tracker = new PersonTracker({ holdMs: 3000 });
  const bystander = box(0.2, 0.5, 0.15, 0.5);
  const first = run(tracker, 0, 1000, () => [box(0.55, 0.5, 0.25, 0.7), bystander]);
  const id = first.targetId;

  const held = run(tracker, 1000, 3500, () => [bystander]);
  assert.equal(held.targetId, id, "still held 2.5 s after walking away");

  const released = run(tracker, 3500, 5000, () => [bystander]);
  assert.notEqual(released.targetId, id);
  assert.ok(released.targetId !== null, "bystander becomes the new target");
});

test("a look-alike box does not steal a lost target when it looks different", () => {
  // Fake appearance: whoever stands right of x = 0.58 wears blue, the target red.
  const red = Float32Array.from([1, 0]);
  const blue = Float32Array.from([0, 1]);
  const tracker = new PersonTracker({ sampler: (b) => (b.x + b.w / 2 > 0.58 ? blue : red) });

  const first = run(tracker, 0, 1000, () => [box(0.5, 0.5, 0.25, 0.7)]);
  const id = first.targetId;

  // Target vanishes and a bigger, different-looking person appears partly over
  // their position (IoU ≈ 0.35: enough to continue a track, not enough to be sure).
  const snap = run(tracker, 1000, 2000, () => [box(0.62, 0.5, 0.3, 0.8)]);
  assert.equal(snap.targetId, id);
  assert.equal(snap.tracks.find((t) => t.isTarget).lost, true, "target is held, not moved onto the intruder");
});

test("manual select pins a different person and release returns to auto", () => {
  const tracker = new PersonTracker();
  const people = () => [box(0.5, 0.5, 0.3, 0.8), box(0.15, 0.5, 0.14, 0.45)];
  const first = run(tracker, 0, 1000, people);
  const other = first.tracks.find((t) => !t.isTarget);
  assert.ok(tracker.select(other.id));
  const pinned = run(tracker, 1000, 2000, people);
  assert.equal(pinned.targetId, other.id);
  assert.equal(pinned.pinned, true);
  tracker.release();
  const auto = run(tracker, 2000, 3000, people);
  assert.equal(auto.targetId, first.targetId);
});

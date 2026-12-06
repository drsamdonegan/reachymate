// Multi-person tracker with a sticky target.
//
// Pure logic, no DOM: boxes are {x, y, w, h} in normalised [0, 1] image
// coordinates. The same file is unit-tested under `node --test`.
//
// Design goals, in order:
//   1. Every visible human gets a stable track (so the overlay does not flicker).
//   2. One track is the target. It is picked automatically as the most
//      central / closest person and then held: nobody can take the target away
//      by walking through the frame or standing in front.
//   3. The target is only released after it has been missing for `holdMs`.

export const DEFAULTS = {
  // Association
  iouGate: 0.2, // minimum IoU for a detection to continue a track
  strongIou: 0.5, // at or above this the target accepts a match without an appearance check
  smoothing: 0.55, // EMA weight of the newest detection (1 = no smoothing)
  // Track lifecycle
  confirmHits: 3, // detections needed before a track is drawn
  trackTtlMs: 700, // how long a non-target track coasts without detections
  // Target selection
  acquireMs: 450, // a person must be tracked this long before they can become the target
  holdMs: 3000, // how long a missing target is kept before another person is picked
  minTargetSize: 0.12, // sqrt(area) below this is "too far away" to auto-select
  centreWeight: 0.65, // 0 = pick purely by size, 1 = pick purely by how central
  // Re-acquisition of a missing target
  reacquireBase: 0.12, // search radius (fraction of frame width) right after the loss
  reacquireGrowth: 0.2, // extra radius per second lost
  reacquireMax: 0.5,
  appearanceGate: 0.55, // histogram-intersection similarity needed when position is ambiguous
};

const area = (b) => Math.max(0, b.w) * Math.max(0, b.h);
const cx = (b) => b.x + b.w / 2;
const cy = (b) => b.y + b.h / 2;

export function iou(a, b) {
  const x1 = Math.max(a.x, b.x);
  const y1 = Math.max(a.y, b.y);
  const x2 = Math.min(a.x + a.w, b.x + b.w);
  const y2 = Math.min(a.y + a.h, b.y + b.h);
  const inter = Math.max(0, x2 - x1) * Math.max(0, y2 - y1);
  const union = area(a) + area(b) - inter;
  return union > 0 ? inter / union : 0;
}

/** Histogram intersection of two normalised histograms, in [0, 1]. */
export function similarity(a, b) {
  if (!a || !b || a.length !== b.length) return null;
  let s = 0;
  for (let i = 0; i < a.length; i++) s += Math.min(a[i], b[i]);
  return s;
}

/** How good a target a box would be: big (close) and near the middle. */
export function targetScore(box, opts = DEFAULTS) {
  const size = Math.sqrt(area(box));
  const offCentre = Math.min(1, Math.abs(cx(box) - 0.5) / 0.5);
  const centrality = 1 - offCentre;
  return size * (1 - opts.centreWeight + opts.centreWeight * centrality);
}

export class PersonTracker {
  /**
   * @param {object} [options] overrides for DEFAULTS
   * @param {(box) => Float32Array|null} [options.sampler] returns an appearance
   *   signature (normalised colour histogram) for a box in the current frame.
   */
  constructor(options = {}) {
    const { sampler = null, ...rest } = options;
    this.opts = { ...DEFAULTS, ...rest };
    this.sampler = sampler;
    this.tracks = [];
    this.nextId = 1;
    this.targetId = null;
    this.pinned = false; // true when a human picked the target by hand
    this.lastT = null;
  }

  get target() {
    return this.tracks.find((t) => t.id === this.targetId) || null;
  }

  /** Tracks that should be drawn. */
  get visible() {
    return this.tracks.filter((t) => t.confirmed);
  }

  /** Pin the target to a specific track (tap-to-select). */
  select(id) {
    const track = this.tracks.find((t) => t.id === id && t.confirmed);
    if (!track) return false;
    this.targetId = id;
    this.pinned = true;
    track.signature = this._sample(track.box);
    return true;
  }

  /** Keep the current target but let the normal hold/re-pick rules apply again. */
  unpin() {
    this.pinned = false;
  }

  /** Drop the target and go back to automatic selection. */
  release() {
    this.targetId = null;
    this.pinned = false;
  }

  /**
   * Feed one frame of detections.
   * @param {{x:number,y:number,w:number,h:number,score?:number}[]} detections
   * @param {number} t timestamp in milliseconds
   */
  update(detections, t) {
    const o = this.opts;
    const dt = this.lastT === null ? 0 : Math.max(0, (t - this.lastT) / 1000);
    this.lastT = t;

    // 1. Predict where each track should be now. Only tracks seen on the
    //    previous frame are moved; a coasting track stays where it was last seen.
    for (const tr of this.tracks) {
      tr.pred =
        tr.misses === 0
          ? { x: tr.box.x + tr.vx * dt, y: tr.box.y + tr.vy * dt, w: tr.box.w, h: tr.box.h }
          : tr.box;
    }

    // 2. Greedy association by IoU, best pairs first. A person walking through
    //    the frame already has a track of their own, which fits their detection
    //    far better than the target's does, so they keep their own identity.
    const pairs = [];
    this.tracks.forEach((tr, ti) => {
      detections.forEach((det, di) => {
        const v = iou(tr.pred, det);
        if (v >= o.iouGate) pairs.push({ ti, di, v });
      });
    });
    pairs.sort((a, b) => b.v - a.v);
    const trackTaken = new Set();
    const detTaken = new Set();
    const matches = [];
    for (const p of pairs) {
      if (trackTaken.has(p.ti) || detTaken.has(p.di)) continue;
      const tr = this.tracks[p.ti];
      // The target is harder to move: a weak overlap must also look like the
      // target. This stops a new, closer person from inheriting the lock.
      if (tr.id === this.targetId && p.v < o.strongIou) {
        const sim = similarity(tr.signature, this._sample(detections[p.di]));
        if (sim !== null && sim < o.appearanceGate) continue;
      }
      trackTaken.add(p.ti);
      detTaken.add(p.di);
      matches.push(p);
    }

    for (const { ti, di, v } of matches) this._applyMatch(this.tracks[ti], detections[di], t, dt, v);

    // 3. Unmatched tracks coast.
    this.tracks.forEach((tr, ti) => {
      if (trackTaken.has(ti)) return;
      if (tr.misses === 0) tr.lostAt = t;
      tr.misses += 1;
      tr.vx = 0;
      tr.vy = 0;
    });

    // 4. A missing target gets first pick of the leftover detections (and of
    //    tracks born since it went missing) before anything new is created.
    const target = this.target;
    if (target && target.misses > 0) this._reacquire(target, detections, detTaken, t, dt);

    // 5. Leftover detections start new tracks.
    detections.forEach((det, di) => {
      if (detTaken.has(di)) return;
      this.tracks.push({
        id: this.nextId++,
        box: { x: det.x, y: det.y, w: det.w, h: det.h },
        pred: null,
        vx: 0,
        vy: 0,
        score: det.score ?? 1,
        hits: 1,
        misses: 0,
        bornAt: t,
        lastSeen: t,
        lostAt: null,
        confirmed: o.confirmHits <= 1,
        signature: null,
      });
    });

    // 6. Retire stale tracks. The target outlives everyone else by holdMs.
    this.tracks = this.tracks.filter((tr) => {
      const ttl = tr.id === this.targetId ? o.holdMs : tr.confirmed ? o.trackTtlMs : 0;
      return tr.misses === 0 || t - tr.lastSeen <= ttl;
    });
    if (this.targetId !== null && !this.target) this.release();

    // 7. Pick a target if there is none.
    if (this.targetId === null) this._autoSelect(t);

    return this.snapshot(t);
  }

  snapshot(t = this.lastT ?? 0) {
    const o = this.opts;
    return {
      targetId: this.targetId,
      pinned: this.pinned,
      tracks: this.visible.map((tr) => ({
        id: tr.id,
        box: { ...tr.box },
        score: tr.score,
        isTarget: tr.id === this.targetId,
        lost: tr.misses > 0,
        // 1 → just lost, 0 → about to be released (only meaningful for the target)
        hold: tr.misses > 0 ? Math.max(0, 1 - (t - tr.lastSeen) / o.holdMs) : 1,
      })),
    };
  }

  _sample(box) {
    if (!this.sampler) return null;
    try {
      return this.sampler(box) || null;
    } catch {
      return null;
    }
  }

  _applyMatch(tr, det, t, dt, overlap) {
    const o = this.opts;
    const a = tr.misses > 0 ? 1 : o.smoothing; // snap straight back after a gap
    const prevCx = cx(tr.box);
    const prevCy = cy(tr.box);
    tr.box = {
      x: tr.box.x + (det.x - tr.box.x) * a,
      y: tr.box.y + (det.y - tr.box.y) * a,
      w: tr.box.w + (det.w - tr.box.w) * a,
      h: tr.box.h + (det.h - tr.box.h) * a,
    };
    if (dt > 0 && tr.misses === 0) {
      tr.vx += ((cx(tr.box) - prevCx) / dt - tr.vx) * 0.5;
      tr.vy += ((cy(tr.box) - prevCy) / dt - tr.vy) * 0.5;
    }
    tr.score = det.score ?? tr.score;
    tr.hits += 1;
    tr.misses = 0;
    tr.lastSeen = t;
    tr.lostAt = null;
    if (!tr.confirmed && tr.hits >= o.confirmHits) tr.confirmed = true;

    // Keep the target's appearance fresh, but only while nobody overlaps it,
    // so the signature never learns what an occluder looks like.
    if (tr.id === this.targetId && this.sampler && overlap >= o.strongIou) {
      const crowded = this.tracks.some((other) => other !== tr && iou(other.box, tr.box) > 0.15);
      if (!crowded) {
        const sig = this._sample(tr.box);
        if (sig) tr.signature = tr.signature ? blend(tr.signature, sig, 0.1) : sig;
      }
    }
  }

  _reacquire(target, detections, detTaken, t, dt) {
    const o = this.opts;
    const lostFor = (t - target.lastSeen) / 1000;
    const radius = Math.min(o.reacquireMax, o.reacquireBase + o.reacquireGrowth * lostFor);

    const candidates = [];
    detections.forEach((det, di) => {
      if (!detTaken.has(di)) candidates.push({ box: det, di, track: null });
    });
    for (const tr of this.tracks) {
      // A track that only appeared after the target vanished may be the target
      // under a new id (they moved fast, or the detector blinked).
      if (tr !== target && tr.misses === 0 && tr.bornAt >= (target.lostAt ?? t)) {
        candidates.push({ box: tr.box, di: -1, track: tr });
      }
    }

    let best = null;
    for (const c of candidates) {
      const dist = Math.hypot(cx(c.box) - cx(target.box), cy(c.box) - cy(target.box));
      if (dist > radius) continue;
      const ratio = area(c.box) / Math.max(1e-6, area(target.box));
      if (ratio < 0.4 || ratio > 2.5) continue;
      const sim = similarity(target.signature, this._sample(c.box));
      const overlap = iou(c.box, target.box);
      // Without an appearance signature fall back to "it is where they were".
      const ok = sim === null ? overlap >= o.iouGate : sim >= o.appearanceGate;
      if (!ok) continue;
      const rank = (sim ?? overlap) - dist;
      if (!best || rank > best.rank) best = { ...c, rank };
    }
    if (!best) return;

    if (best.track) this.tracks = this.tracks.filter((tr) => tr !== best.track);
    else detTaken.add(best.di);
    this._applyMatch(target, best.box, t, dt, 0);
  }

  _autoSelect(t) {
    const o = this.opts;
    let best = null;
    for (const tr of this.tracks) {
      if (!tr.confirmed || tr.misses > 0) continue;
      if (t - tr.bornAt < o.acquireMs) continue;
      if (Math.sqrt(area(tr.box)) < o.minTargetSize) continue;
      const s = targetScore(tr.box, o);
      if (!best || s > best.s) best = { tr, s };
    }
    if (best) {
      this.targetId = best.tr.id;
      this.pinned = false;
      best.tr.signature = this._sample(best.tr.box);
    }
  }
}

function blend(a, b, w) {
  const out = new Float32Array(a.length);
  for (let i = 0; i < a.length; i++) out[i] = a[i] * (1 - w) + b[i] * w;
  return out;
}

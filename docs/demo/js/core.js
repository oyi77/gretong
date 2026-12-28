/* gretong demo film — shared Canvas 2D helpers. Deterministic: every pose is
   derived from the frame index n, so exports replay identically. */
"use strict";

const W = 1920, H = 1080, FPS = 60, FRAMES = 2232; // 37.2 s = 62 beats @ 100 BPM
const CUTS = [144, 576, 864, 1440, 1872, 2016];
const PROMPT = "PS C:\\gretong>";

const C = {
  bg: "#070B10",
  panel: "#0D141D",
  panelHeader: "#111A24",
  bar: "#1A2732",
  border: "#223040",
  borderSoft: "#1A2632",
  ink: "#F2EEE5",
  soft: "#C4CDD6",
  textDim: "#A9B7C6",
  muted: "#8391A0",
  dim: "#556575",
  mint: "#7CE8C0",
  mintRgb: "124,232,192",
  amber: "#FFBC73",
  amberRgb: "255,188,115",
  sky: "#8BCBFF",
  skyRgb: "139,203,255"
};

const SANS = '"Segoe UI", "Helvetica Neue", Arial, sans-serif';
const MONO = '"Cascadia Mono", "Consolas", "Courier New", monospace';

const clamp = (v, a = 0, b = 1) => Math.max(a, Math.min(b, v));
const lerp = (a, b, t) => a + (b - a) * t;
const easeOutCubic = t => 1 - Math.pow(1 - clamp(t), 3);
const easeInOutCubic = t => {
  t = clamp(t);
  return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
};
const easeOutBack = t => {
  t = clamp(t);
  const c1 = 1.25, c3 = c1 + 1;
  return 1 + c3 * Math.pow(t - 1, 3) + c1 * Math.pow(t - 1, 2);
};
const prog = (s, a, b) => (b === a ? (s >= b ? 1 : 0) : clamp((s - a) / (b - a)));

let ctx = null;

function setFont(px, weight = 400, mono = false, style = "") {
  ctx.font = `${style} ${weight} ${px}px ${mono ? MONO : SANS}`.trim();
}

function rrPath(x, y, w, h, r) {
  r = Math.min(r, w / 2, h / 2);
  ctx.beginPath();
  ctx.roundRect(x, y, w, h, r);
}

function rrFill(x, y, w, h, r, fill, stroke = null, lw = 1.5) {
  rrPath(x, y, w, h, r);
  if (fill) { ctx.fillStyle = fill; ctx.fill(); }
  if (stroke) { ctx.strokeStyle = stroke; ctx.lineWidth = lw; ctx.stroke(); }
}

function tracked(text, x, y, spacing, align = "left") {
  const chars = Array.from(text);
  const widths = chars.map(ch => ctx.measureText(ch).width);
  const total = widths.reduce((a, b) => a + b, 0) + spacing * Math.max(0, chars.length - 1);
  let cur = align === "right" ? x - total : align === "center" ? x - total / 2 : x;
  const oldAlign = ctx.textAlign;
  ctx.textAlign = "left";
  chars.forEach((ch, i) => {
    ctx.fillText(ch, cur, y);
    cur += widths[i] + spacing;
  });
  ctx.textAlign = oldAlign;
  return total;
}

function drawSegs(x, y, segs, opts = {}) {
  const size = opts.size || 28;
  const mono = opts.mono !== false;
  const weight = opts.weight || 400;
  for (const seg of segs) {
    setFont(seg.size || size, seg.w || weight, mono);
    ctx.fillStyle = seg.c || C.ink;
    ctx.fillText(seg.t, x, y);
    x += ctx.measureText(seg.t).width;
  }
  return x;
}

function measureSegs(segs, opts = {}) {
  const size = opts.size || 28;
  const mono = opts.mono !== false;
  const weight = opts.weight || 400;
  let x = 0;
  for (const seg of segs) {
    setFont(seg.size || size, seg.w || weight, mono);
    x += ctx.measureText(seg.t).width;
  }
  return x;
}

function withIn(alpha, dy, fn) {
  if (alpha <= 0) return;
  ctx.save();
  ctx.globalAlpha *= alpha;
  ctx.translate(0, dy);
  fn();
  ctx.restore();
}

function revealLine(s, start, dur, dyAmt, fn) {
  if (s < start) return;
  const a = easeOutCubic(prog(s, start, start + dur));
  ctx.save();
  ctx.globalAlpha *= a;
  ctx.translate(0, lerp(dyAmt, 0, a));
  fn();
  ctx.restore();
}

function typeCount(s, start, end, total) {
  if (s < start) return 0;
  if (s >= end) return total;
  return Math.floor(((s - start) / (end - start)) * total);
}

function makeBackground() {
  const bg = document.createElement("canvas");
  bg.width = W; bg.height = H;
  const g = bg.getContext("2d");

  g.fillStyle = C.bg;
  g.fillRect(0, 0, W, H);

  let grad = g.createRadialGradient(1120, 350, 0, 1120, 350, 1080);
  grad.addColorStop(0, "rgba(31, 77, 82, 0.36)");
  grad.addColorStop(0.55, "rgba(17, 40, 50, 0.18)");
  grad.addColorStop(1, "rgba(7, 11, 16, 0)");
  g.fillStyle = grad;
  g.fillRect(0, 0, W, H);

  grad = g.createRadialGradient(170, 1010, 0, 170, 1010, 760);
  grad.addColorStop(0, "rgba(39, 48, 92, 0.20)");
  grad.addColorStop(1, "rgba(7, 11, 16, 0)");
  g.fillStyle = grad;
  g.fillRect(0, 0, W, H);

  g.fillStyle = "rgba(155, 185, 200, 0.065)";
  for (let y = 72; y < H; y += 48) {
    for (let x = 72; x < W; x += 48) {
      g.beginPath();
      g.arc(x, y, 1.15, 0, Math.PI * 2);
      g.fill();
    }
  }

  g.strokeStyle = "rgba(124, 232, 192, 0.035)";
  g.lineWidth = 1.5;
  for (const r of [300, 440, 580]) {
    g.beginPath();
    g.arc(1730, 50, r, 0.15, Math.PI * 0.95);
    g.stroke();
  }

  grad = g.createLinearGradient(0, 760, 0, H);
  grad.addColorStop(0, "rgba(0,0,0,0)");
  grad.addColorStop(1, "rgba(0,0,0,0.28)");
  g.fillStyle = grad;
  g.fillRect(0, 760, W, 320);

  return bg;
}

let bgCanvas = null;

function drawCheck(cx, cy, radius, scale = 1, alpha = 1, color = C.mint, rgb = C.mintRgb) {
  if (alpha <= 0 || scale <= 0) return;
  ctx.save();
  ctx.globalAlpha *= alpha;
  ctx.translate(cx, cy);
  ctx.scale(scale, scale);
  ctx.beginPath();
  ctx.arc(0, 0, radius, 0, Math.PI * 2);
  ctx.fillStyle = `rgba(${rgb}, 0.14)`;
  ctx.fill();
  ctx.strokeStyle = color;
  ctx.lineWidth = 1.8;
  ctx.stroke();
  ctx.beginPath();
  ctx.moveTo(-radius * 0.42, radius * 0.02);
  ctx.lineTo(-radius * 0.1, radius * 0.34);
  ctx.lineTo(radius * 0.48, -radius * 0.3);
  ctx.strokeStyle = color;
  ctx.lineWidth = 2.4;
  ctx.lineCap = "round";
  ctx.lineJoin = "round";
  ctx.stroke();
  ctx.restore();
}

function drawBadge(xRight, top, badge) {
  if (!badge) return;
  const text = badge.text || "";
  setFont(17, 500, true);
  const tw = ctx.measureText(text).width;
  const dotW = badge.dot ? 17 : 0;
  const padX = 14;
  const pw = Math.round(tw + dotW + padX * 2);
  const ph = 28;
  const px = xRight - pw;
  rrFill(px, top, pw, ph, 14,
    badge.fill || "rgba(124, 232, 192, 0.07)",
    badge.stroke || "rgba(124, 232, 192, 0.28)", 1.2);
  let tx = px + padX;
  if (badge.dot) {
    ctx.save();
    ctx.beginPath();
    ctx.arc(tx + 4, top + ph / 2, 4, 0, Math.PI * 2);
    ctx.fillStyle = badge.dotColor || badge.color || C.mint;
    if (badge.pulse !== undefined) {
      ctx.shadowColor = badge.dotColor || badge.color || C.mint;
      ctx.shadowBlur = 8 + 5 * (0.5 + 0.5 * Math.sin(badge.pulse * 0.18));
    }
    ctx.fill();
    ctx.restore();
    tx += 17;
  }
  setFont(17, 500, true);
  ctx.fillStyle = badge.color || C.mint;
  ctx.fillText(text, tx, top + 19);
}

function neutralBadge(text) {
  return {
    text,
    color: C.muted,
    fill: "rgba(160, 180, 200, 0.06)",
    stroke: "rgba(160, 180, 200, 0.22)"
  };
}

function liveBadge(text, frame, color = C.mint) {
  return {
    text, dot: true, pulse: frame, color,
    fill: "rgba(124, 232, 192, 0.07)",
    stroke: "rgba(124, 232, 192, 0.32)"
  };
}

function drawChrome(n, activeStep, showWordmark = true, showSteps = true) {
  // Thin progress rail across the top edge.
  ctx.fillStyle = "rgba(124, 232, 192, 0.12)";
  ctx.fillRect(0, 0, W, 3);
  const p = clamp(n / (FRAMES - 1));
  ctx.fillStyle = "rgba(124, 232, 192, 0.9)";
  ctx.fillRect(0, 0, W * p, 3);

  if (showWordmark) {
    ctx.save();
    ctx.beginPath();
    ctx.arc(124, 65, 6.5, 0, Math.PI * 2);
    ctx.fillStyle = C.mint;
    ctx.shadowColor = "rgba(124, 232, 192, 0.8)";
    ctx.shadowBlur = 16;
    ctx.fill();
    ctx.restore();
    setFont(29, 600, false);
    ctx.fillStyle = C.ink;
    ctx.fillText("gretong", 142, 76);

    setFont(16, 500, true);
    const vw = ctx.measureText("v1.0.4").width + 24;
    rrFill(266, 52, vw, 28, 14, "rgba(124, 232, 192, 0.06)", "rgba(124, 232, 192, 0.24)", 1.1);
    setFont(16, 500, true);
    ctx.fillStyle = "rgba(124, 232, 192, 0.86)";
    ctx.fillText("v1.0.4", 278, 71);
  }

  if (showSteps && activeStep >= 0) {
    const labels = ["Install", "Start", "Request", "Relay", "Stop"];
    const nums = ["01", "02", "03", "04", "05"];
    const gap = 28;
    const widths = labels.map((label, i) => {
      setFont(16, 600, true);
      const nw = ctx.measureText(nums[i]).width;
      setFont(20, 600, false);
      return nw + 8 + ctx.measureText(label).width;
    });
    const total = widths.reduce((a, b) => a + b, 0) + gap * (labels.length - 1);
    let x = W - 112 - total;
    const y = 73;
    labels.forEach((label, i) => {
      const active = i === activeStep;
      const past = i < activeStep;
      const numColor = active ? C.mint : past ? C.muted : C.dim;
      const labelColor = active ? C.mint : past ? C.textDim : C.dim;
      setFont(16, 600, true);
      ctx.fillStyle = numColor;
      ctx.fillText(nums[i], x, y);
      const nw = ctx.measureText(nums[i]).width;
      setFont(20, 600, false);
      ctx.fillStyle = labelColor;
      ctx.fillText(label, x + nw + 8, y);
      if (active) {
        ctx.fillStyle = "rgba(124, 232, 192, 0.75)";
        ctx.fillRect(x, y + 10, widths[i], 2);
      }
      x += widths[i] + gap;
    });
  }
}

function drawHeading(s, kicker, title) {
  const a = easeOutCubic(prog(s, 0, 12));
  withIn(a, lerp(14, 0, a), () => {
    setFont(22, 600, false);
    ctx.fillStyle = C.mint;
    tracked(kicker, 112, 170, 3.0, "left");
    setFont(62, 600, false);
    ctx.fillStyle = C.ink;
    ctx.fillText(title, 112, 244);
  });
}

function drawTerminalShell(x, y, w, h, title, badge) {
  ctx.save();
  ctx.shadowColor = "rgba(0, 0, 0, 0.55)";
  ctx.shadowBlur = 54;
  ctx.shadowOffsetY = 26;
  rrFill(x, y, w, h, 24, C.panel, C.border, 1.5);
  ctx.restore();

  ctx.save();
  ctx.beginPath();
  ctx.roundRect(x, y, w, h, 24);
  ctx.clip();
  ctx.fillStyle = C.panelHeader;
  ctx.fillRect(x, y, w, 54);
  ctx.fillStyle = C.border;
  ctx.fillRect(x, y + 54, w, 1);
  ctx.restore();

  rrFill(x + 28, y + 15, 28, 26, 7, "rgba(124, 232, 192, 0.09)", "rgba(124, 232, 192, 0.32)", 1.2);
  setFont(15, 700, true);
  ctx.fillStyle = C.mint;
  ctx.fillText(">_", x + 34, y + 34);

  setFont(21, 500, false);
  ctx.fillStyle = C.textDim;
  ctx.fillText(title, x + 70, y + 33);

  if (badge) drawBadge(x + w - 28, y + 13, badge);

  ctx.save();
  ctx.strokeStyle = "rgba(255, 255, 255, 0.045)";
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.roundRect(x + 1.5, y + 1.5, w - 3, h - 3, 22.5);
  ctx.stroke();
  ctx.restore();
}

function drawTypedCmd(x, y, prompt, cmd, s, start, end, enter, opts = {}) {
  const size = opts.size || 28;
  const gap = opts.gap !== undefined ? opts.gap : 16;
  if (s < start - 6) return;
  const n = typeCount(s, start, end, cmd.length);
  const typing = s >= start && s < end;
  const pre = s >= start - 6 && s < start;
  const waiting = s >= Math.max(start, end) && s < enter;
  ctx.save();
  setFont(size, 400, true);
  ctx.fillStyle = opts.promptColor || C.mint;
  ctx.fillText(prompt, x, y);
  const pw = ctx.measureText(prompt).width;
  const cx = x + pw + gap;
  const shown = cmd.slice(0, n);
  ctx.fillStyle = opts.cmdColor || C.ink;
  ctx.fillText(shown, cx, y);
  if (typing || ((pre || waiting) && Math.floor(s / 16) % 2 === 0)) {
    const cw = ctx.measureText(shown).width;
    ctx.fillStyle = C.mint;
    ctx.fillRect(cx + cw + 2, y - size * 0.84, Math.max(11, size * 0.5), size * 1.04);
  }
  ctx.restore();
}

function drawIdlePrompt(x, y, s, startFrame, size = 28) {
  if (s < startFrame) return;
  ctx.save();
  setFont(size, 400, true);
  ctx.fillStyle = C.mint;
  ctx.fillText(PROMPT, x, y);
  const pw = ctx.measureText(PROMPT).width;
  if (Math.floor((s - startFrame) / 18) % 2 === 0) {
    ctx.fillStyle = C.mint;
    ctx.fillRect(x + pw + 16, y - size * 0.84, Math.max(11, size * 0.5), size * 1.04);
  }
  ctx.restore();
}

function drawCaption(s, startFrame, leftSegs, rightSegs, baseline = 884) {
  const a = easeOutCubic(prog(s, startFrame, startFrame + 12));
  if (a <= 0) return;
  ctx.save();
  ctx.globalAlpha *= a;
  ctx.translate(0, lerp(10, 0, a));
  ctx.fillStyle = C.mint;
  ctx.fillRect(112, baseline - 27, 4, 30);
  drawSegs(134, baseline, leftSegs, { size: 29, mono: false, weight: 500 });
  if (rightSegs && rightSegs.length) {
    const rw = measureSegs(rightSegs, { size: 20, mono: true, weight: 400 });
    let rx = 1808 - rw;
    for (const seg of rightSegs) {
      setFont(20, seg.w || 400, true);
      ctx.fillStyle = seg.c || C.muted;
      ctx.fillText(seg.t, rx, baseline - 2);
      rx += ctx.measureText(seg.t).width;
    }
  }
  ctx.restore();
}

function drawFlow(s, nodes, links, t0, centerY, alpha = 1) {
  if (alpha <= 0) return;
  const h = 52;
  ctx.save();
  ctx.globalAlpha *= alpha;

  // Base connectors.
  for (const link of links) {
    const a = nodes[link.a], b = nodes[link.b];
    const x1 = a.x + a.w, x2 = b.x;
    ctx.strokeStyle = C.borderSoft;
    ctx.lineWidth = 2;
    ctx.lineCap = "round";
    ctx.beginPath();
    ctx.moveTo(x1, centerY);
    ctx.lineTo(x2, centerY);
    ctx.stroke();
  }

  // Active/completed connector strokes and traveling pulses.
  for (const link of links) {
    if (s < link.start) continue;
    const a = nodes[link.a], b = nodes[link.b];
    const x1 = a.x + a.w, x2 = b.x;
    const t = prog(s, link.start, link.end);
    const p = easeInOutCubic(t);
    const done = s >= link.end;
    const col = b.col || C.mint;
    const rgb = b.rgb || C.mintRgb;
    ctx.save();
    ctx.strokeStyle = `rgba(${rgb}, ${done ? 0.5 : 0.85})`;
    ctx.lineWidth = 2.2;
    ctx.lineCap = "round";
    ctx.beginPath();
    ctx.moveTo(x1, centerY);
    ctx.lineTo(done ? x2 : lerp(x1, x2, p), centerY);
    ctx.stroke();
    if (!done) {
      const px = lerp(x1, x2, p);
      ctx.beginPath();
      ctx.arc(px, centerY, 6.5, 0, Math.PI * 2);
      ctx.fillStyle = "#EFFFF8";
      ctx.shadowColor = `rgba(${rgb}, 0.95)`;
      ctx.shadowBlur = 20;
      ctx.fill();
      ctx.beginPath();
      ctx.arc(px, centerY, 2.8, 0, Math.PI * 2);
      ctx.fillStyle = col;
      ctx.fill();
    }
    ctx.restore();
  }

  // Nodes.
  nodes.forEach((node, i) => {
    const active = i === 0 ? s >= t0 : s >= links[i - 1].end;
    const y = centerY - h / 2;
    const col = node.col || C.mint;
    const rgb = node.rgb || C.mintRgb;
    ctx.save();
    if (active) {
      ctx.shadowColor = `rgba(${rgb}, 0.35)`;
      ctx.shadowBlur = 22;
      rrFill(node.x, y, node.w, h, h / 2, `rgba(${rgb}, 0.075)`, col, 1.6);
    } else {
      rrFill(node.x, y, node.w, h, h / 2, "rgba(13, 20, 28, 0.86)", C.borderSoft, 1.3);
    }
    ctx.restore();
    setFont(23, 600, false);
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillStyle = active ? col : C.dim;
    ctx.fillText(node.label, node.x + node.w / 2, centerY + 1);
    ctx.textAlign = "left";
    ctx.textBaseline = "alphabetic";

    if (i > 0) {
      const arr = links[i - 1].end;
      if (s >= arr && s < arr + 16) {
        const t = (s - arr) / 16;
        const grow = 9 * easeOutCubic(t);
        rrPath(node.x - grow, y - grow, node.w + 2 * grow, h + 2 * grow, h / 2 + grow);
        ctx.strokeStyle = `rgba(${rgb}, ${(1 - t) * 0.55})`;
        ctx.lineWidth = 2;
        ctx.stroke();
      }
    }
  });

  ctx.restore();
}

/* gretong demo film — stop and end-card scenes. */

function sceneStop(s) {
  drawChrome(1872 + s, 4, true, true);
  drawHeading(s, "05 / STOP", "Stop both services.");
  const ent = easeOutCubic(prog(s, 0, 12));

  let badge;
  if (s < 36) badge = liveBadge(":30200 online", s);
  else if (s < 72) badge = neutralBadge("relay stopped");
  else badge = neutralBadge("all stopped");

  withIn(ent, lerp(18, 0, ent), () => {
    drawTerminalShell(112, 286, 1696, 420, "Windows PowerShell — gretong demo", badge);

    drawTypedCmd(158, 398, PROMPT, ".\\gretong.exe relay stop", s, 8, 26, 28);
    revealLine(s, 36, 8, 8, () => {
      drawSegs(158, 454, [{ t: "relay stopped", c: C.soft }], { size: 28, mono: true });
    });

    drawTypedCmd(158, 522, PROMPT, ".\\gretong.exe stop", s, 46, 62, 64);
    revealLine(s, 72, 8, 8, () => {
      const endX = drawSegs(158, 578, [{ t: "stopped", c: C.soft }], { size: 28, mono: true });
      const sc = easeOutBack(prog(s, 78, 90));
      drawCheck(endX + 28, 568, 13, sc, prog(s, 78, 84));
    });

    drawIdlePrompt(158, 648, s, 88);
  });

  drawCaption(s, 14, [
    { t: "State, cooldowns and logs stay in ", c: C.soft },
    { t: "~/.gretong", c: C.ink, w: 600 },
    { t: ".", c: C.soft }
  ], [
    { t: "gretong start to run again", c: C.muted }
  ], 882);
}

function sceneEnd(s) {
  drawChrome(2016 + s, -1, false, false);

  // Soft mint pool of light behind the end lockup.
  const glowA = easeOutCubic(prog(s, 0, 30));
  ctx.save();
  ctx.globalAlpha *= glowA;
  const grad = ctx.createRadialGradient(960, 520, 0, 960, 520, 700);
  grad.addColorStop(0, "rgba(124, 232, 192, 0.085)");
  grad.addColorStop(0.5, "rgba(124, 232, 192, 0.025)");
  grad.addColorStop(1, "rgba(124, 232, 192, 0)");
  ctx.fillStyle = grad;
  ctx.fillRect(0, 0, W, H);
  ctx.restore();

  // Wordmark lockup.
  const e1 = easeOutCubic(prog(s, 0, 24));
  withIn(e1, lerp(16, 0, e1), () => {
    setFont(112, 600, false);
    const textW = ctx.measureText("gretong").width;
    const total = 42 + textW;
    const startX = 960 - total / 2;
    const dotX = startX + 10;
    const dotY = 365;
    const glow = 24 + 5 * Math.sin(s * 0.08);
    ctx.save();
    ctx.beginPath();
    ctx.arc(dotX, dotY, 10, 0, Math.PI * 2);
    ctx.fillStyle = C.mint;
    ctx.shadowColor = "rgba(124, 232, 192, 0.85)";
    ctx.shadowBlur = glow;
    ctx.fill();
    ctx.restore();
    setFont(112, 600, false);
    ctx.fillStyle = C.ink;
    ctx.fillText("gretong", startX + 42, 404);
  });

  // Tagline.
  const e2 = easeOutCubic(prog(s, 10, 32));
  withIn(e2, lerp(10, 0, e2), () => {
    setFont(40, 500, false);
    ctx.fillStyle = "#D6DEE7";
    ctx.textAlign = "center";
    ctx.fillText("Free models. One local endpoint.", 960, 492);
    ctx.textAlign = "left";
  });

  // URL pill.
  const e3 = easeOutCubic(prog(s, 24, 50));
  if (e3 > 0) {
    const url = "github.com/oyi77/gretong";
    setFont(35, 600, true);
    const tw = ctx.measureText(url).width;
    const inner = 12 + 16 + tw;
    const pw = inner + 84;
    const px = 960 - pw / 2;
    const py = 566, ph = 76;
    const dotX = px + 42 + 6;
    const textX = px + 42 + 12 + 16;
    withIn(e3, lerp(14, 0, e3), () => {
      ctx.save();
      ctx.shadowColor = "rgba(124, 232, 192, 0.14)";
      ctx.shadowBlur = 38;
      rrFill(px, py, pw, ph, 38, "rgba(13, 24, 28, 0.94)", "rgba(124, 232, 192, 0.48)", 1.6);
      ctx.restore();
      ctx.beginPath();
      ctx.arc(dotX, py + ph / 2, 6, 0, Math.PI * 2);
      ctx.fillStyle = C.mint;
      ctx.shadowColor = "rgba(124, 232, 192, 0.7)";
      ctx.shadowBlur = 12;
      ctx.fill();
      ctx.shadowBlur = 0;
      setFont(35, 600, true);
      ctx.fillStyle = C.mint;
      ctx.fillText(url, textX, py + 50);
    });
  }

  // Index line and build line.
  const e4 = easeOutCubic(prog(s, 40, 62));
  withIn(e4, lerp(8, 0, e4), () => {
    setFont(21, 600, false);
    ctx.fillStyle = C.muted;
    tracked("INSTALL  ·  DEMO  ·  DOCS  ·  RELEASES", 960, 704, 3.0, "center");
  });

  const e5 = easeOutCubic(prog(s, 48, 70));
  withIn(e5, lerp(8, 0, e5), () => {
    setFont(22, 400, true);
    ctx.fillStyle = C.dim;
    ctx.textAlign = "center";
    ctx.fillText("v1.0.4  ·  Windows exe, Python wheel, pip", 960, 746);
    ctx.textAlign = "left";
  });
}

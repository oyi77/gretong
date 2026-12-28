/* gretong demo film — hook, install and start scenes. */

function sceneHook(n) {
  const s = n;
  drawChrome(n, -1, true, false);

  const a1 = easeOutCubic(prog(s, 2, 20));
  withIn(a1, lerp(18, 0, a1), () => {
    setFont(22, 600, false);
    ctx.fillStyle = C.mint;
    tracked("LOCAL OPENAI-COMPATIBLE GATEWAY", 112, 248, 3.2, "left");
    setFont(82, 600, false);
    ctx.fillStyle = C.ink;
    ctx.fillText("Free models. One local endpoint.", 112, 346);
    setFont(29, 400, false);
    ctx.fillStyle = C.soft;
    ctx.fillText("gretong turns Workers AI and opencode.ai into one OpenAI-compatible API.", 112, 412);
  });

  const ep = easeOutCubic(prog(s, 8, 26));
  withIn(ep, lerp(22, 0, ep), () => {
    const px = 112, py = 466, pw = 1696, ph = 390;
    ctx.save();
    ctx.shadowColor = "rgba(0, 0, 0, 0.5)";
    ctx.shadowBlur = 48;
    ctx.shadowOffsetY = 22;
    rrFill(px, py, pw, ph, 24, C.panel, C.border, 1.5);
    ctx.restore();

    ctx.save();
    ctx.beginPath();
    ctx.roundRect(px, py, pw, ph, 24);
    ctx.clip();
    ctx.fillStyle = C.panelHeader;
    ctx.fillRect(px, py, pw, 52);
    ctx.fillStyle = C.border;
    ctx.fillRect(px, py + 52, pw, 1);
    ctx.restore();

    rrFill(px + 28, py + 13, 28, 26, 7, "rgba(124, 232, 192, 0.09)", "rgba(124, 232, 192, 0.32)", 1.2);
    setFont(15, 700, true);
    ctx.fillStyle = C.mint;
    ctx.fillText(">_", px + 34, py + 32);
    setFont(21, 500, false);
    ctx.fillStyle = C.textDim;
    ctx.fillText("gretong · local gateway", px + 70, py + 32);
    drawBadge(px + pw - 28, py + 12, {
      text: "OpenAI API", color: C.mint,
      fill: "rgba(124, 232, 192, 0.07)", stroke: "rgba(124, 232, 192, 0.28)"
    });

    // Divider between request and response halves.
    ctx.fillStyle = C.borderSoft;
    ctx.fillRect(1094, 542, 1, 280);

    // Request.
    revealLine(s, 12, 10, 8, () => {
      setFont(26, 600, true);
      ctx.fillStyle = C.mint;
      ctx.fillText("POST /v1/chat/completions", 156, 586);
    });
    revealLine(s, 18, 12, 8, () => {
      drawSegs(156, 640, [
        { t: "{ ", c: C.dim },
        { t: '"model"', c: C.soft },
        { t: ": ", c: C.dim },
        { t: '"@grt/iii/big-pickle"', c: C.amber, w: 600 },
        { t: ",", c: C.dim }
      ], { size: 26, mono: true });
    });
    revealLine(s, 24, 12, 8, () => {
      drawSegs(156, 686, [
        { t: '  "messages"', c: C.soft },
        { t: ": [{ ", c: C.dim },
        { t: '"role"', c: C.soft },
        { t: ": ", c: C.dim },
        { t: '"user"', c: C.sky },
        { t: ", ", c: C.dim },
        { t: '"content"', c: C.soft },
        { t: ": ", c: C.dim },
        { t: '"Say OK"', c: C.ink },
        { t: " }] }", c: C.dim }
      ], { size: 26, mono: true });
    });
    revealLine(s, 32, 12, 8, () => {
      setFont(22, 500, true);
      ctx.fillStyle = C.mint;
      ctx.fillText("→", 156, 744);
      ctx.fillStyle = C.muted;
      ctx.fillText("http://127.0.0.1:20218/v1", 190, 744);
    });

    // Pulse linking request to response.
    if (s >= 36 && s < 84) {
      const fade = prog(s, 36, 42) * (1 - prog(s, 72, 80));
      const p = easeInOutCubic(prog(s, 36, 72));
      const ppX = lerp(970, 1128, p);
      ctx.save();
      ctx.globalAlpha *= fade;
      ctx.strokeStyle = "rgba(124, 232, 192, 0.22)";
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.moveTo(970, 664);
      ctx.lineTo(1128, 664);
      ctx.stroke();
      ctx.beginPath();
      ctx.arc(ppX, 664, 6.5, 0, Math.PI * 2);
      ctx.fillStyle = "#EFFFF8";
      ctx.shadowColor = "rgba(124, 232, 192, 0.95)";
      ctx.shadowBlur = 20;
      ctx.fill();
      ctx.restore();
    }

    // Response.
    revealLine(s, 40, 10, 8, () => {
      setFont(19, 600, false);
      ctx.fillStyle = C.muted;
      tracked("RESPONSE", 1150, 586, 2.6, "left");
    });
    revealLine(s, 36, 10, 8, () => {
      setFont(24, 500, true);
      ctx.fillStyle = C.amber;
      ctx.fillText('"@grt/iii/big-pickle"', 1150, 638);
    });
    revealLine(s, 44, 10, 8, () => {
      setFont(20, 500, true);
      ctx.fillStyle = C.muted;
      ctx.fillText("choices[0].message.content", 1150, 694);
    });

    if (s >= 70) {
      const popT = easeOutBack(prog(s, 72, 84));
      const present = prog(s, 70, 76);
      // 200 OK pill.
      ctx.save();
      ctx.globalAlpha *= present;
      ctx.translate(1722, 577);
      ctx.scale(popT, popT);
      rrFill(-54, -17, 108, 34, 17, "rgba(124, 232, 192, 0.10)", "rgba(124, 232, 192, 0.55)", 1.4);
      setFont(19, 600, true);
      ctx.fillStyle = C.mint;
      ctx.textAlign = "center";
      ctx.fillText("200 OK", 0, 7);
      ctx.textAlign = "left";
      ctx.restore();

      // The answer.
      const okPop = easeOutBack(prog(s, 72, 86));
      ctx.save();
      ctx.globalAlpha *= present;
      ctx.translate(1150, 788);
      ctx.scale(okPop, okPop);
      setFont(76, 700, true);
      ctx.fillStyle = C.mint;
      ctx.shadowColor = "rgba(124, 232, 192, 0.45)";
      ctx.shadowBlur = 28;
      ctx.fillText('"OK"', 0, 0);
      ctx.restore();

      const checkT = easeOutBack(prog(s, 84, 96));
      drawCheck(1362, 760, 18, checkT, prog(s, 84, 90));
    }
  });

  const af = easeOutCubic(prog(s, 36, 56));
  withIn(af, lerp(10, 0, af), () => {
    setFont(19, 600, false);
    ctx.fillStyle = C.muted;
    tracked("WORKERS AI  ·  OPENCODE.AI III  ·  9ROUTER RELAY", 112, 930, 2.6, "left");
    setFont(20, 500, true);
    ctx.fillStyle = C.dim;
    const right = "v1.0.4 · Windows exe, wheel, pip";
    const rw = ctx.measureText(right).width;
    ctx.fillText(right, 1808 - rw, 930);
  });
}

const INSTALL_C1 = '$u = "https://github.com/oyi77/gretong/releases/latest/download"';
const INSTALL_C2 = 'irm "$u/gretong-windows-x64.exe" -OutFile gretong.exe';
const INSTALL_C3 = '.\\gretong.exe --version';

function sceneInstall(s) {
  drawChrome(144 + s, 0, true, true);
  drawHeading(s, "01 / INSTALL", "One file. No Python.");
  const ent = easeOutCubic(prog(s, 0, 12));

  let badge;
  if (s >= 344) {
    badge = liveBadge("ready", s);
  } else if (s >= 288) {
    badge = {
      text: "16.7 MB · downloaded", color: C.mint,
      fill: "rgba(124, 232, 192, 0.07)", stroke: "rgba(124, 232, 192, 0.32)"
    };
  } else {
    badge = neutralBadge("Windows x64");
  }

  withIn(ent, lerp(18, 0, ent), () => {
    drawTerminalShell(112, 286, 1696, 480, "Windows PowerShell — gretong demo", badge);

    drawTypedCmd(158, 398, PROMPT, INSTALL_C1, s, 14, 104, 108);
    drawTypedCmd(158, 456, PROMPT, INSTALL_C2, s, 112, 180, 182);

    // Download row with progress bar.
    revealLine(s, 184, 10, 8, () => {
      const label = "Downloading gretong-windows-x64.exe";
      setFont(24, 400, true);
      ctx.fillStyle = C.soft;
      ctx.fillText(label, 158, 516);
      const lw = ctx.measureText(label).width;
      const bx = 158 + lw + 30;
      const bw = 520;
      const p = easeInOutCubic(prog(s, 188, 288));
      const done = s >= 288;
      rrFill(bx, 502, bw, 12, 6, C.bar);
      if (p > 0) {
        const fillW = Math.max(10, bw * p);
        ctx.save();
        if (done) {
          ctx.shadowColor = "rgba(124, 232, 192, 0.5)";
          ctx.shadowBlur = 14;
        }
        rrFill(bx, 502, fillW, 12, 6, C.mint);
        ctx.restore();
      }
      const tx = bx + bw + 24;
      setFont(21, 600, true);
      ctx.fillStyle = done ? C.mint : C.muted;
      const status = done ? "16.7 MB" : `${Math.round(p * 100)}%`;
      ctx.fillText(status, tx, 516);
      if (done) {
        const tw = ctx.measureText(status).width;
        const sc = easeOutBack(prog(s, 288, 300));
        drawCheck(tx + tw + 26, 508, 11, sc, prog(s, 288, 294));
      }
    });

    drawTypedCmd(158, 590, PROMPT, INSTALL_C3, s, 298, 336, 338);

    revealLine(s, 342, 8, 8, () => {
      setFont(28, 400, true);
      ctx.fillStyle = C.ink;
      ctx.fillText("gretong 1.0.4", 158, 650);
      const tw = ctx.measureText("gretong 1.0.4").width;
      const sc = easeOutBack(prog(s, 346, 358));
      drawCheck(158 + tw + 28, 640, 13, sc, prog(s, 346, 352));
    });

    drawIdlePrompt(158, 704, s, 360);
  });

  drawCaption(s, 18, [
    { t: "Standalone Windows binary — ", c: C.soft },
    { t: "no Python, no git, no pip.", c: C.ink }
  ], [
    { t: "macOS / Linux: ", c: C.muted },
    { t: "install.sh | sh", c: C.soft }
  ], 882);
}

function sceneStart(s) {
  drawChrome(576 + s, 1, true, true);
  drawHeading(s, "02 / START", "Start the gateway.");
  const ent = easeOutCubic(prog(s, 0, 12));
  const badge = s >= 72
    ? liveBadge(":20218 online", s)
    : neutralBadge("starting…");

  withIn(ent, lerp(18, 0, ent), () => {
    drawTerminalShell(112, 286, 1696, 480, "Windows PowerShell — gretong demo", badge);

    drawTypedCmd(158, 398, PROMPT, ".\\gretong.exe start", s, 12, 46, 48);

    revealLine(s, 62, 8, 8, () => {
      drawSegs(158, 456, [
        { t: "gretong:", c: C.mint },
        { t: " started on port ", c: C.soft },
        { t: "20218", c: C.amber },
        { t: ", farming on", c: C.soft }
      ], { size: 28, mono: true });
    });
    revealLine(s, 72, 8, 8, () => {
      drawSegs(158, 506, [
        { t: "api: ", c: C.muted },
        { t: "http://127.0.0.1:20218/v1", c: C.ink }
      ], { size: 28, mono: true });
    });

    drawTypedCmd(158, 584, PROMPT, ".\\gretong.exe status", s, 90, 124, 126);

    revealLine(s, 138, 8, 8, () => {
      const segs = [
        { t: "gretong:", c: C.mint },
        { t: " running on port ", c: C.soft },
        { t: "20218", c: C.amber },
        { t: " (pid ", c: C.muted },
        { t: "4821", c: C.soft },
        { t: ")", c: C.muted }
      ];
      const endX = drawSegs(158, 642, segs, { size: 28, mono: true });
      const sc = easeOutBack(prog(s, 146, 158));
      drawCheck(endX + 28, 632, 13, sc, prog(s, 146, 152));
    });

    drawIdlePrompt(158, 704, s, 156);
  });

  drawCaption(s, 26, [
    { t: "Gateway runs in the background at ", c: C.soft },
    { t: "http://127.0.0.1:20218/v1", c: C.ink }
  ], [
    { t: "OpenAI + Anthropic compatible", c: C.muted }
  ], 882);
}

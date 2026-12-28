/* gretong demo film — request and relay scenes. */

const REQ_C1 = "curl.exe http://127.0.0.1:20218/v1/chat/completions `";
const REQ_C2 = '  -H "Content-Type: application/json" `';
const REQ_C3 = "  -d '{\"model\":\"@grt/iii/big-pickle\",\"messages\":[{\"role\":\"user\",\"content\":\"Say OK\"}]}'";

const REQ_NODES = [
  { x: 213, w: 222, label: "OpenAI client", col: C.mint, rgb: C.mintRgb },
  { x: 595, w: 320, label: "gateway :20218", col: C.mint, rgb: C.mintRgb },
  { x: 1095, w: 250, label: "III engine", col: C.amber, rgb: C.amberRgb },
  { x: 1529, w: 178, label: "200 OK", col: C.mint, rgb: C.mintRgb }
];
const REQ_LINKS = [
  { a: 0, b: 1, start: 220, end: 252 },
  { a: 1, b: 2, start: 256, end: 288 },
  { a: 2, b: 3, start: 292, end: 324 }
];

const REQ_RESPONSE = [
  [{ t: "{", c: C.dim }],
  [{ t: '  "model": ', c: C.soft }, { t: '"@grt/iii/big-pickle"', c: C.amber }, { t: ",", c: C.dim }],
  [{ t: '  "choices": [{', c: C.soft }],
  [{ t: '    "message": { "role": ', c: C.soft }, { t: '"assistant"', c: C.sky }, { t: ",", c: C.dim }],
  [{ t: '      "content": ', c: C.soft }, { t: '"OK"', c: C.mint, special: "ok" }, { t: " }", c: C.dim }],
  [{ t: "    }]", c: C.soft }],
  [{ t: "}", c: C.dim }]
];

function sceneRequest(s) {
  drawChrome(864 + s, 2, true, true);
  drawHeading(s, "03 / REQUEST", "Send one OpenAI-compatible request.");
  const ent = easeOutCubic(prog(s, 0, 12));
  const okFrame = 324;

  const badge = s >= okFrame
    ? {
        text: "200 OK", color: C.mint,
        fill: "rgba(124, 232, 192, 0.09)", stroke: "rgba(124, 232, 192, 0.42)"
      }
    : neutralBadge("OpenAI-compatible");

  withIn(ent, lerp(18, 0, ent), () => {
    drawTerminalShell(112, 286, 1696, 520, "Windows PowerShell — gretong demo", badge);

    drawTypedCmd(158, 388, PROMPT, REQ_C1, s, 10, 70, 74, { size: 26, gap: 14 });
    drawTypedCmd(158, 430, ">>", REQ_C2, s, 74, 110, 114, { size: 26, gap: 12, promptColor: C.muted });
    drawTypedCmd(158, 472, ">>", REQ_C3, s, 116, 202, 208, { size: 26, gap: 12, promptColor: C.muted });

    // JSON response arrives line by line.
    REQ_RESPONSE.forEach((segs, i) => {
      revealLine(s, 252 + i * 5, 8, 7, () => {
        let x = 158;
        const y = 520 + i * 33;
        for (const seg of segs) {
          if (seg.special === "ok") {
            const active = s >= okFrame;
            setFont(24, active ? 700 : 400, true);
            ctx.fillStyle = active ? C.mint : C.amber;
            if (active) {
              const t = clamp((s - okFrame) / 10);
              const sc = lerp(0.84, 1, easeOutBack(t));
              ctx.save();
              ctx.shadowColor = "rgba(124, 232, 192, 0.55)";
              ctx.shadowBlur = 16;
              ctx.translate(x, y);
              ctx.scale(sc, sc);
              ctx.fillText(seg.t, 0, 0);
              ctx.restore();
            } else {
              ctx.fillText(seg.t, x, y);
            }
            x += ctx.measureText(seg.t).width;
          } else {
            setFont(24, 400, true);
            ctx.fillStyle = seg.c;
            ctx.fillText(seg.t, x, y);
            x += ctx.measureText(seg.t).width;
          }
        }
      });
    });

    drawIdlePrompt(158, 766, s, 342);
  });

  const flowAlpha = easeOutCubic(prog(s, 210, 224));
  drawFlow(s, REQ_NODES, REQ_LINKS, 216, 856, flowAlpha);

  drawCaption(s, 338, [
    { t: "Explicit ", c: C.soft },
    { t: "@grt/iii/...", c: C.amber, w: 600 },
    { t: " always stays on the III engine.", c: C.soft }
  ], [
    { t: 'also works with "stream": true', c: C.muted }
  ], 976);
}

const RELAY_NODES = [
  { x: 420, w: 190, label: "9Router", col: C.mint, rgb: C.mintRgb },
  { x: 780, w: 310, label: "relay :30200", col: C.mint, rgb: C.mintRgb },
  { x: 1260, w: 240, label: "III engine", col: C.amber, rgb: C.amberRgb }
];
const RELAY_LINKS = [
  { a: 0, b: 1, start: 168, end: 204 },
  { a: 1, b: 2, start: 208, end: 252 }
];

function sceneRelay(s) {
  drawChrome(1440 + s, 3, true, true);
  drawHeading(s, "04 / RELAY · OPTIONAL", "Run the standalone relay.");
  const ent = easeOutCubic(prog(s, 0, 12));
  const badge = s >= 72
    ? liveBadge(":30200 online", s)
    : neutralBadge("stdlib only");

  withIn(ent, lerp(18, 0, ent), () => {
    drawTerminalShell(112, 286, 1696, 420, "Windows PowerShell — gretong demo", badge);

    drawTypedCmd(158, 392, PROMPT, ".\\gretong.exe relay start --port 30200", s, 12, 50, 52);

    revealLine(s, 62, 8, 8, () => {
      drawSegs(158, 450, [
        { t: "relay:", c: C.mint },
        { t: " started on port ", c: C.soft },
        { t: "30200", c: C.amber }
      ], { size: 28, mono: true });
    });
    revealLine(s, 72, 8, 8, () => {
      drawSegs(158, 496, [
        { t: "api: ", c: C.muted },
        { t: "http://127.0.0.1:30200/v1", c: C.ink }
      ], { size: 28, mono: true });
    });

    drawTypedCmd(158, 562, PROMPT, ".\\gretong.exe relay status", s, 88, 120, 122);

    revealLine(s, 134, 8, 8, () => {
      const endX = drawSegs(158, 620, [
        { t: "relay:", c: C.mint },
        { t: " running on port ", c: C.soft },
        { t: "30200", c: C.amber },
        { t: " (pid ", c: C.muted },
        { t: "7312", c: C.soft },
        { t: ")", c: C.muted }
      ], { size: 28, mono: true });
      const sc = easeOutBack(prog(s, 144, 156));
      drawCheck(endX + 28, 610, 13, sc, prog(s, 144, 150));
    });

    drawIdlePrompt(158, 660, s, 154);
  });

  const flowAlpha = easeOutCubic(prog(s, 150, 164));
  drawFlow(s, RELAY_NODES, RELAY_LINKS, 156, 796, flowAlpha);

  drawCaption(s, 236, [
    { t: "Same III engine — point ", c: C.soft },
    { t: "9Router", c: C.ink, w: 600 },
    { t: " or a LAN client at ", c: C.soft },
    { t: ":30200", c: C.amber, w: 600 },
    { t: ".", c: C.soft }
  ], [
    { t: "docs/RELAY.md · bearer auth optional", c: C.muted }
  ], 928);
}

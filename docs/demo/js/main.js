/* gretong demo film — frame dispatcher, Cinetic render hook and preview player. */
"use strict";

const canvas = document.getElementById("stage");
ctx = canvas.getContext("2d", { alpha: false });
bgCanvas = makeBackground();

function drawFilm(f, n) {
  n = ((Math.floor(n) % FRAMES) + FRAMES) % FRAMES;
  ctx.setTransform(1, 0, 0, 1, 0, 0);
  ctx.globalAlpha = 1;
  ctx.shadowColor = "transparent";
  ctx.shadowBlur = 0;
  ctx.shadowOffsetX = 0;
  ctx.shadowOffsetY = 0;
  ctx.textAlign = "left";
  ctx.textBaseline = "alphabetic";
  ctx.drawImage(bgCanvas, 0, 0);

  if (n < 144) sceneHook(n);
  else if (n < 576) sceneInstall(n - 144);
  else if (n < 864) sceneStart(n - 576);
  else if (n < 1440) sceneRequest(n - 864);
  else if (n < 1872) sceneRelay(n - 1440);
  else if (n < 2016) sceneStop(n - 1872);
  else sceneEnd(n - 2016);

  ctx.setTransform(1, 0, 0, 1, 0, 0);
  ctx.globalAlpha = 1;
  ctx.shadowColor = "transparent";
  ctx.shadowBlur = 0;
  ctx.shadowOffsetX = 0;
  ctx.shadowOffsetY = 0;
  ctx.textAlign = "left";
  ctx.textBaseline = "alphabetic";
}

const RENDER = new URLSearchParams(location.search).get("cinetic") === "render";

if (RENDER) {
  document.body.classList.add("render");
  window.cinetic = {
    canvas,
    fps: FPS,
    frames: FRAMES,
    cuts: CUTS,
    ready: Promise.all([
      document.fonts.ready,
      document.fonts.load('600 62px "Segoe UI"'),
      document.fonts.load('400 28px "Consolas"'),
      document.fonts.load('700 76px "Consolas"')
    ]),
    draw(f, n) {
      drawFilm(f, n);
    }
  };
} else {
  const playBtn = document.getElementById("playBtn");
  const scrub = document.getElementById("scrub");
  const clock = document.getElementById("clock");
  const audio = document.getElementById("previewAudio");
  // Loaded only in preview mode so frame-exact rendering never fetches it.
  audio.src = "audio/preview-mix.m4a";
  audio.load();
  const DURATION = FRAMES / FPS;
  let playing = false;
  let cur = 0;
  let last = 0;

  scrub.max = DURATION;

  function fmt(t) {
    return t.toFixed(1).padStart(4, "0");
  }

  function paint() {
    scrub.value = String(cur);
    clock.textContent = `${fmt(cur)} / ${DURATION.toFixed(1)} s`;
    drawFilm(cur * FPS, Math.min(FRAMES - 1, Math.floor(cur * FPS)));
  }

  function syncAudio() {
    if (!audio || audio.readyState < 2) return;
    if (Math.abs(audio.currentTime - cur) > 0.12) {
      try { audio.currentTime = Math.min(cur, audio.duration || cur); } catch (_) {}
    }
  }

  function stop() {
    playing = false;
    playBtn.textContent = "Play";
    if (audio) audio.pause();
  }

  function start() {
    if (cur >= DURATION - 0.02) cur = 0;
    playing = true;
    playBtn.textContent = "Pause";
    last = 0;
    if (audio) {
      try { audio.currentTime = cur; } catch (_) {}
      const p = audio.play();
      if (p && p.catch) p.catch(() => {});
    }
    requestAnimationFrame(tick);
  }

  function tick(ts) {
    if (!playing) return;
    if (last) cur += (ts - last) / 1000;
    last = ts;
    if (cur >= DURATION) {
      cur = DURATION;
      stop();
    }
    syncAudio();
    paint();
    if (playing) requestAnimationFrame(tick);
  }

  playBtn.addEventListener("click", () => {
    if (playing) stop(); else start();
  });
  canvas.addEventListener("click", () => {
    if (playing) stop(); else start();
  });
  scrub.addEventListener("input", () => {
    cur = Math.max(0, Math.min(DURATION, Number(scrub.value) || 0));
    last = 0;
    syncAudio();
    paint();
  });
  audio.addEventListener("ended", () => {
    if (playing) stop();
  });

  paint();
}

// Bakes the valley behind the pages (the World section of app.css) into pictures:
//
//   node tools/world/bake.mjs [width]
//
// day.svg and dusk.svg here are the scene, 1440 × 900, with filters (turbulence,
// displacement, blur) far too costly to draw on every frame. What stands still becomes one
// picture per theme; what moves (the floating island and the islet, the light under the
// arch, the rays, the river's sparkles, the birds) becomes a picture of its own, cropped
// to where it shows. A moving layer is drawn over the whole still scene, so whatever the
// scene puts in front of it is painted onto it ("source-atop": its alpha stays, its colour
// is what the layers in front make of it). A breathing layer is drawn at full strength:
// the page sets its opacity. The pictures go to src/clern/web/static/img/world/ (width
// 3440 by default: an ultrawide screen; the rest scale down), and the script prints where
// each cropped one stands, for app.css. The whole scene standing still, as a page shows
// it to who prefers less motion, goes to macos/world/: the window's own screens draw it.
//
// The menu's frosted glass is baked too (<theme>-glass.webp): the scene standing still,
// without what twinkles, blurred and saturated as the menu's backdrop-filter would make
// it, at a quarter of the size, as nothing sharp is left in it. The page lays it where the
// valley is. A live blur as tall as the window over twinkling fireflies WebKit redraws in
// strips, and they flicker.
//
// The stars, the fireflies and the lantern on the island are not baked: the page draws
// them with CSS at the places of their circles in dusk.svg (left = cx / 1440, top =
// cy / 900), a star in its colour as seen through the scene's veil.
//
// Needs Node and Google Chrome (CHROME names another build). The application never runs it:
// the pictures are committed.
import { spawn } from "node:child_process";
import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const here = dirname(fileURLToPath(import.meta.url));
const out = join(here, "..", "..", "src", "clern", "web", "static", "img", "world");
const stillOut = join(here, "..", "..", "macos", "world");
const W = Number(process.argv[2] || 3440);
const H = Math.round((W * 900) / 1440);
const DEBUG_PORT = 9341;
const PROFILE = mkdtempSync(join(tmpdir(), "clern-world-"));
const CHROME =
  process.env.CHROME || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";

const scene = (name) => readFileSync(join(here, `${name}.svg`), "utf8");

const chrome = spawn(
  CHROME,
  [
    "--headless=new",
    "--disable-gpu",
    "--no-first-run",
    "--no-default-browser-check",
    `--user-data-dir=${PROFILE}`,
    `--remote-debugging-port=${DEBUG_PORT}`,
    "about:blank",
  ],
  { stdio: "ignore" },
);
const sleep = (ms) => new Promise((done) => setTimeout(done, ms));

async function pageSocket() {
  for (let i = 0; i < 100; i++) {
    try {
      const list = await (await fetch(`http://127.0.0.1:${DEBUG_PORT}/json/list`)).json();
      const page = list.find((t) => t.type === "page");
      if (page) return page.webSocketDebuggerUrl;
    } catch {}
    await sleep(100);
  }
  throw new Error("chrome did not start");
}

const ws = new WebSocket(await pageSocket());
await new Promise((done) => ws.addEventListener("open", done));
let next = 0;
const pending = new Map();
ws.addEventListener("message", (event) => {
  const msg = JSON.parse(event.data);
  if (msg.id && pending.has(msg.id)) {
    const { resolve, reject } = pending.get(msg.id);
    pending.delete(msg.id);
    if (msg.error) reject(new Error(JSON.stringify(msg.error)));
    else resolve(msg.result);
  }
});
const send = (method, params = {}) =>
  new Promise((resolve, reject) => {
    const id = ++next;
    pending.set(id, { resolve, reject });
    ws.send(JSON.stringify({ id, method, params }));
  });

// Runs in the page.
async function bakeInPage(themes, W, H) {
  const NS = "http://www.w3.org/2000/svg";
  const role = (el) => {
    const cls = el.getAttribute("class") || "";
    const filter = el.getAttribute("filter") || "";
    if (cls.includes("bob")) return "bob";
    if (cls.includes("fly")) return "birds";
    if (cls.includes("breathe")) {
      if (el.tagName === "rect") return "bloom";
      if (el.querySelector('[fill*="ray"]')) return "rays";
      return "sparkles";
    }
    if (el.querySelector(".twinkle")) return filter ? "fireflies" : "stars";
    if (filter.includes("grain")) return "grain";
    return "static";
  };
  const isIslet = (el) => /^M88[34] 52/.test(el.getAttribute("d") || "");

  async function render(defs, parts) {
    const svg =
      `<svg xmlns="${NS}" width="${W}" height="${H}" viewBox="0 0 1440 900" ` +
      `preserveAspectRatio="none">${defs}${parts.join("")}</svg>`;
    const img = new Image();
    img.src = URL.createObjectURL(new Blob([svg], { type: "image/svg+xml" }));
    await img.decode();
    const canvas = new OffscreenCanvas(W, H);
    const ctx = canvas.getContext("2d");
    ctx.drawImage(img, 0, 0, W, H);
    return ctx.getImageData(0, 0, W, H);
  }

  // The layer as the layers in front of it make it look; nothing where they hide it.
  function behind(layer, front) {
    const o = layer.data;
    const l = front.data;
    const out = new ImageData(layer.width, layer.height);
    const d = out.data;
    for (let i = 0; i < o.length; i += 4) {
      const oa = o[i + 3];
      const la = l[i + 3];
      if (oa === 0 || la === 255) continue;
      const t = la / 255;
      d[i] = l[i] * t + o[i] * (1 - t);
      d[i + 1] = l[i + 1] * t + o[i + 1] * (1 - t);
      d[i + 2] = l[i + 2] * t + o[i + 2] * (1 - t);
      d[i + 3] = oa;
    }
    return out;
  }

  function box(image) {
    const a = image.data;
    let x0 = image.width, y0 = image.height, x1 = -1, y1 = -1;
    for (let y = 0; y < image.height; y++) {
      for (let x = 0; x < image.width; x++) {
        if (a[(y * image.width + x) * 4 + 3] > 1) {
          if (x < x0) x0 = x;
          if (x > x1) x1 = x;
          if (y < y0) y0 = y;
          if (y > y1) y1 = y;
        }
      }
    }
    return x1 < 0 ? null : [x0, y0, x1 + 1, y1 + 1];
  }

  // The scene as seen through the menu: blurred by `blur` scene units (the drawing is 1440
  // wide) and saturated as the menu's --blur-menu does, then a quarter of the size. The
  // edge pixels are stretched outward first, so that the blur does not fade the edges.
  function frost(image, blur) {
    const { width: w, height: h } = image;
    const sigma = (blur * W) / 1440;
    const pad = Math.ceil(4 * sigma);
    const scene = new OffscreenCanvas(w, h);
    scene.getContext("2d").putImageData(image, 0, 0);
    const wide = new OffscreenCanvas(w + 2 * pad, h + 2 * pad);
    const g = wide.getContext("2d");
    g.imageSmoothingEnabled = false;
    g.drawImage(scene, pad, pad);
    // From the scene (x, y, width, height) to the margin (x, y, width, height).
    const margins = [
      [0, 0, w, 1, pad, 0, w, pad],
      [0, h - 1, w, 1, pad, pad + h, w, pad],
      [0, 0, 1, h, 0, pad, pad, h],
      [w - 1, 0, 1, h, pad + w, pad, pad, h],
      [0, 0, 1, 1, 0, 0, pad, pad],
      [w - 1, 0, 1, 1, pad + w, 0, pad, pad],
      [0, h - 1, 1, 1, 0, pad + h, pad, pad],
      [w - 1, h - 1, 1, 1, pad + w, pad + h, pad, pad],
    ];
    for (const margin of margins) g.drawImage(scene, ...margin);
    const blurred = new OffscreenCanvas(wide.width, wide.height);
    const b = blurred.getContext("2d");
    b.filter = `blur(${sigma}px) saturate(140%)`;
    b.drawImage(wide, 0, 0);
    const small = new OffscreenCanvas(Math.round(w / 4), Math.round(h / 4));
    const s = small.getContext("2d");
    s.imageSmoothingQuality = "high";
    s.drawImage(blurred, pad, pad, w, h, 0, 0, small.width, small.height);
    return s.getImageData(0, 0, small.width, small.height);
  }

  async function encode(image, [x0, y0, x1, y1], quality) {
    const canvas = new OffscreenCanvas(x1 - x0, y1 - y0);
    canvas.getContext("2d").putImageData(image, -x0, -y0);
    const blob = await canvas.convertToBlob({ type: "image/webp", quality });
    const bytes = new Uint8Array(await blob.arrayBuffer());
    let text = "";
    for (let i = 0; i < bytes.length; i += 0x8000)
      text += String.fromCharCode(...bytes.subarray(i, i + 0x8000));
    return btoa(text);
  }

  const layers = {}; // name -> {theme: ImageData}
  const files = {};
  const stills = {};
  for (const [theme, text] of Object.entries(themes)) {
    const doc = new DOMParser().parseFromString(text, "image/svg+xml");
    const root = doc.documentElement;
    const defs = new XMLSerializer().serializeToString(root.querySelector("defs"));
    const kids = [...root.children].filter((el) => el.tagName !== "defs");
    const roles = kids.map(role);
    const html = (el) => new XMLSerializer().serializeToString(el);
    // The grain, a faint noise over everything, goes into the still scene only: on a
    // moving layer it would cost much and show little.
    const stillAfter = (index) =>
      kids.filter((el, i) => i > index && roles[i] === "static").map(html);

    files[`${theme}.webp`] = await encode(
      await render(
        defs,
        kids.filter((el, i) => roles[i] === "static" || roles[i] === "grain").map(html),
      ),
      [0, 0, W, H],
      0.9,
    );
    stills[`${theme}.webp`] = await encode(await render(defs, kids.map(html)), [0, 0, W, H], 0.85);
    // The menu's blur(24px) is 12 units of the drawing on a stage 2900 px wide: between a
    // window of 16:10 and an ultrawide one.
    const glass = frost(
      await render(
        defs,
        kids.filter((el, i) => roles[i] !== "stars" && roles[i] !== "fireflies").map(html),
      ),
      12,
    );
    files[`${theme}-glass.webp`] = await encode(glass, [0, 0, glass.width, glass.height], 0.9);

    const moving = {};
    for (const [i, el] of kids.entries()) {
      const r = roles[i];
      if (r === "bob") {
        // The island and the islet bob apart; the lantern on the island is the page's.
        const parts = [...el.children];
        const light = parts.find((p) => (p.getAttribute("class") || "").includes("breathe"));
        const island = parts.filter((p) => p !== light && !isIslet(p)).map(html);
        const islet = parts.filter(isIslet).map(html);
        moving.island = [`<g>${island.join("")}</g>`, i];
        moving.islet = [`<g>${islet.join("")}</g>`, i];
      } else if (r !== "static" && r !== "grain" && r !== "stars" && r !== "fireflies") {
        // The opacity of a breathing layer holds only while it does not breathe: the page
        // gives it, so the picture is drawn at full strength.
        const copy = el.cloneNode(true);
        if ((el.getAttribute("class") || "").includes("breathe")) copy.removeAttribute("opacity");
        copy.removeAttribute("class");
        moving[r] = [html(copy), i];
      }
    }
    for (const [name, [part, index]] of Object.entries(moving)) {
      const image = behind(await render(defs, [part]), await render(defs, stillAfter(index)));
      (layers[name] ||= {})[theme] = image;
    }
  }

  // One crop for both themes, so that a layer stands in the same place in each.
  const boxes = {};
  for (const [name, byTheme] of Object.entries(layers)) {
    let union = null;
    for (const image of Object.values(byTheme)) {
      const b = box(image);
      if (!b) continue;
      union = union
        ? [Math.min(union[0], b[0]), Math.min(union[1], b[1]), Math.max(union[2], b[2]), Math.max(union[3], b[3])]
        : b;
    }
    if (!union) continue;
    boxes[name] = union;
    for (const [theme, image] of Object.entries(byTheme))
      files[`${theme}-${name}.webp`] = await encode(image, union, 0.9);
  }
  return { files, boxes, stills };
}

try {
  await send("Runtime.enable");
  const themes = { day: scene("day"), dusk: scene("dusk") };
  const result = await send("Runtime.evaluate", {
    expression: `(${bakeInPage.toString()})(${JSON.stringify(themes)}, ${W}, ${H})`,
    awaitPromise: true,
    returnByValue: true,
  });
  if (result.exceptionDetails) throw new Error(JSON.stringify(result.exceptionDetails));
  const { files, boxes, stills } = result.result.value;
  for (const [dir, written] of [[out, files], [stillOut, stills]]) {
    mkdirSync(dir, { recursive: true });
    for (const [name, data] of Object.entries(written)) {
      const bytes = Buffer.from(data, "base64");
      writeFileSync(join(dir, name), bytes);
      console.log(`${join(dir, name)}: ${bytes.length} bytes`);
    }
  }
  const percent = (value, whole) => `${+((value / whole) * 100).toFixed(3)}%`;
  for (const [name, [x0, y0, x1, y1]] of Object.entries(boxes))
    console.log(
      `.world__${name} { left: ${percent(x0, W)}; top: ${percent(y0, H)}; ` +
        `width: ${percent(x1 - x0, W)}; height: ${percent(y1 - y0, H)}; }`,
    );
} finally {
  ws.close();
  if (chrome.exitCode === null) {
    const exited = new Promise((done) => chrome.once("exit", done));
    chrome.kill();
    await exited;
  }
  rmSync(PROFILE, { recursive: true, force: true });
}

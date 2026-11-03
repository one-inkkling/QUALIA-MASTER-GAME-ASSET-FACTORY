// Generates sample "scanned paper" inputs at runtime so the pipeline can be
// tested immediately: a boxed reference sheet and a 3-floor hand-drawn blueprint.
import { rng } from '../lib/util';

function paper(w: number, h: number, seed: number): { c: HTMLCanvasElement; ctx: CanvasRenderingContext2D; r: () => number } {
  const c = document.createElement('canvas');
  c.width = w;
  c.height = h;
  const ctx = c.getContext('2d', { willReadFrequently: true })!;
  const r = rng(seed);
  ctx.fillStyle = '#f4f1ea';
  ctx.fillRect(0, 0, w, h);
  // paper grain + slight vignette like a phone photo
  const id = ctx.getImageData(0, 0, w, h);
  for (let i = 0; i < id.data.length; i += 4) {
    const n = (r() - 0.5) * 14;
    const x = (i / 4) % w;
    const y = (i / 4 / w) | 0;
    const v = -Math.hypot(x / w - 0.5, y / h - 0.5) * 28;
    id.data[i] += n + v;
    id.data[i + 1] += n + v;
    id.data[i + 2] += n + v - 3;
  }
  ctx.putImageData(id, 0, 0);
  return { c, ctx, r };
}

function wobblyRect(ctx: CanvasRenderingContext2D, r: () => number, x: number, y: number, w: number, h: number, lw = 4) {
  ctx.lineWidth = lw;
  ctx.strokeStyle = '#1c1b1f';
  ctx.lineCap = 'round';
  const pts: [number, number][] = [
    [x, y],
    [x + w, y],
    [x + w, y + h],
    [x, y + h],
  ];
  ctx.beginPath();
  for (let i = 0; i < 4; i++) {
    const [ax, ay] = pts[i];
    const [bx, by] = pts[(i + 1) % 4];
    const steps = 12;
    for (let s = 0; s <= steps; s++) {
      const t = s / steps;
      const px = ax + (bx - ax) * t + (r() - 0.5) * 1.6;
      const py = ay + (by - ay) * t + (r() - 0.5) * 1.6;
      if (i === 0 && s === 0) ctx.moveTo(px, py);
      else ctx.lineTo(px, py);
    }
  }
  ctx.closePath();
  ctx.stroke();
}

function label(ctx: CanvasRenderingContext2D, text: string, x: number, y: number) {
  ctx.fillStyle = '#2b2a30';
  ctx.font = 'bold 20px "Comic Sans MS", "Segoe Print", cursive';
  ctx.fillText(text, x, y);
}

export const REFERENCE_SHEET_LABELS = 'Eye, Nose, Mouth, Hair Tuft, Armor Plate, Weapon Silhouette, Modular Building Panel, Horn';

export function drawReferenceSheet(): string {
  const W = 1240;
  const H = 820;
  const { c, ctx, r } = paper(W, H, 4242);
  const bw = 250;
  const bh = 300;
  const gx = 50;
  const names = REFERENCE_SHEET_LABELS.split(',').map((s) => s.trim().toUpperCase());
  const ink = '#16151a';
  for (let row = 0; row < 2; row++)
    for (let col = 0; col < 4; col++) {
      const i = row * 4 + col;
      const x = 40 + col * (bw + gx);
      const y = 60 + row * (bh + 80);
      label(ctx, `${i + 1}. ${names[i]}`, x, y - 14);
      wobblyRect(ctx, r, x, y, bw, bh, 4);
      const cx = x + bw / 2;
      const cy = y + bh / 2;
      ctx.fillStyle = ink;
      ctx.strokeStyle = ink;
      ctx.lineWidth = 5;
      ctx.beginPath();
      switch (i) {
        case 0: // eye
          ctx.moveTo(cx - 90, cy);
          ctx.quadraticCurveTo(cx, cy - 75, cx + 90, cy);
          ctx.quadraticCurveTo(cx, cy + 75, cx - 90, cy);
          ctx.stroke();
          ctx.beginPath();
          ctx.arc(cx, cy, 32, 0, Math.PI * 2);
          ctx.fill();
          ctx.fillStyle = '#f4f1ea';
          ctx.beginPath();
          ctx.arc(cx + 10, cy - 10, 9, 0, Math.PI * 2);
          ctx.fill();
          break;
        case 1: // nose
          ctx.moveTo(cx - 10, cy - 100);
          ctx.quadraticCurveTo(cx - 20, cy + 10, cx - 55, cy + 50);
          ctx.quadraticCurveTo(cx - 30, cy + 80, cx, cy + 60);
          ctx.quadraticCurveTo(cx + 30, cy + 80, cx + 55, cy + 50);
          ctx.quadraticCurveTo(cx + 25, cy + 10, cx + 12, cy - 100);
          ctx.closePath();
          ctx.fill();
          break;
        case 2: // mouth
          ctx.moveTo(cx - 95, cy);
          ctx.quadraticCurveTo(cx - 40, cy - 50, cx, cy - 25);
          ctx.quadraticCurveTo(cx + 40, cy - 50, cx + 95, cy);
          ctx.quadraticCurveTo(cx, cy + 70, cx - 95, cy);
          ctx.fill();
          break;
        case 3: // hair tuft
          ctx.moveTo(cx - 90, cy + 100);
          for (let k = 0; k < 7; k++) {
            const tx = cx - 90 + k * 30;
            ctx.quadraticCurveTo(tx - 30 + r() * 20, cy - 40, tx + 10 + r() * 30, cy - 110 + r() * 40);
            ctx.quadraticCurveTo(tx + 5, cy + 10, tx + 30, cy + 100);
          }
          ctx.closePath();
          ctx.fill();
          break;
        case 4: { // armor plate with rivets
          ctx.moveTo(cx - 90, cy - 100);
          ctx.lineTo(cx + 90, cy - 100);
          ctx.quadraticCurveTo(cx + 100, cy + 20, cx, cy + 120);
          ctx.quadraticCurveTo(cx - 100, cy + 20, cx - 90, cy - 100);
          ctx.fill();
          ctx.fillStyle = '#f4f1ea';
          for (const [dx, dy] of [[-60, -75], [60, -75], [-50, 10], [50, 10], [0, 70]]) {
            ctx.beginPath();
            ctx.arc(cx + dx, cy + dy, 9, 0, Math.PI * 2);
            ctx.fill();
          }
          break;
        }
        case 5: // weapon silhouette (sword)
          ctx.moveTo(cx, cy - 135);
          ctx.lineTo(cx + 18, cy - 100);
          ctx.lineTo(cx + 15, cy + 45);
          ctx.lineTo(cx + 65, cy + 45);
          ctx.lineTo(cx + 65, cy + 62);
          ctx.lineTo(cx + 10, cy + 62);
          ctx.lineTo(cx + 10, cy + 112);
          ctx.arc(cx, cy + 122, 16, -0.3, Math.PI + 0.3);
          ctx.lineTo(cx - 10, cy + 112);
          ctx.lineTo(cx - 10, cy + 62);
          ctx.lineTo(cx - 65, cy + 62);
          ctx.lineTo(cx - 65, cy + 45);
          ctx.lineTo(cx - 15, cy + 45);
          ctx.lineTo(cx - 18, cy - 100);
          ctx.closePath();
          ctx.fill();
          break;
        case 6: { // modular panel with windows
          ctx.fillRect(cx - 90, cy - 120, 180, 240);
          ctx.fillStyle = '#f4f1ea';
          ctx.fillRect(cx - 70, cy - 95, 60, 80);
          ctx.fillRect(cx + 10, cy - 95, 60, 80);
          ctx.fillRect(cx - 30, cy + 20, 60, 100);
          break;
        }
        case 7: // horn
          ctx.moveTo(cx - 60, cy + 110);
          ctx.quadraticCurveTo(cx - 70, cy - 30, cx + 60, cy - 120);
          ctx.quadraticCurveTo(cx - 10, cy - 10, cx + 30, cy + 110);
          ctx.closePath();
          ctx.fill();
          break;
      }
    }
  ctx.fillStyle = '#5b5960';
  ctx.font = 'italic 16px serif';
  ctx.fillText('QUALIA ref sheet — character & kit parts — scan 01', 40, H - 18);
  return c.toDataURL('image/png');
}

/** Three framed floor plans (Floor 1–3) drawn with thick pencil walls. */
export function drawBlueprint3F(): string {
  const W = 1500;
  const H = 560;
  const { c, ctx, r } = paper(W, H, 9001);
  const fw = 440;
  const fh = 440;
  for (let f = 0; f < 3; f++) {
    const x0 = 30 + f * (fw + 45);
    const y0 = 70;
    label(ctx, `FLOOR ${f + 1}`, x0, y0 - 18);
    wobblyRect(ctx, r, x0, y0, fw, fh, 3);
    // building inside frame
    const bx = x0 + 40;
    const by = y0 + 60;
    const bw = fw - 80;
    const bh = fh - 120;
    ctx.strokeStyle = '#141318';
    ctx.lineWidth = 9;
    ctx.lineCap = 'square';
    const seg = (ax: number, ay: number, bx2: number, by2: number) => {
      ctx.beginPath();
      ctx.moveTo(ax, ay);
      ctx.lineTo(bx2, by2);
      ctx.stroke();
    };
    // exterior walls (entrance gap on floor 1)
    seg(bx, by, bx + bw, by);
    seg(bx + bw, by, bx + bw, by + bh);
    if (f === 0) {
      seg(bx + bw, by + bh, bx + bw * 0.58, by + bh);
      seg(bx + bw * 0.42, by + bh, bx, by + bh);
    } else seg(bx + bw, by + bh, bx, by + bh);
    seg(bx, by + bh, bx, by);
    // corridor
    const cy0 = by + bh * 0.45;
    const cy1 = by + bh * 0.6;
    const door = 26;
    const walls = f === 2 ? [0.5] : f === 1 ? [0.33, 0.66] : [0.3, 0.55, 0.78];
    // north corridor wall with doors
    let last = bx;
    for (const t of walls.concat([1])) {
      const xr = bx + bw * t;
      const mid = (last + xr) / 2;
      seg(last, cy0, mid - door / 2, cy0);
      seg(mid + door / 2, cy0, xr, cy0);
      last = xr;
    }
    last = bx;
    for (const t of walls.concat([1])) {
      const xr = bx + bw * t;
      const mid = (last + xr) / 2;
      seg(last, cy1, mid - door / 2, cy1);
      seg(mid + door / 2, cy1, xr, cy1);
      last = xr;
    }
    // room partitions
    for (const t of walls) {
      seg(bx + bw * t, by, bx + bw * t, cy0);
      seg(bx + bw * t, cy1, bx + bw * t, by + bh);
    }
    // stair core (same on every floor) drawn as filled block
    ctx.fillStyle = '#141318';
    ctx.fillRect(bx + bw - 60, by + 8, 50, 22);
  }
  return c.toDataURL('image/png');
}

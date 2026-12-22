const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
};

const stage = $('stage2d');
const canvas = $('canvas2d');
const coordsEl = $('coords2d');
const fileInput = $('fileInput2d');

let docData = null;     // server response for current 2D file
let svgEl = null;       // active <svg> element when kind is dxf/svg
let baseVB = null;      // [x, y, w, h] initial viewBox
let curVB = null;       // [x, y, w, h] current viewBox
let imgEl = null;       // active <img> element when kind is image
let imgTf = { x: 0, y: 0, scale: 1 };
let panState = null;

/* ------------------------------------------------------------------ UI helpers */
let toastTimer = null;
function toast(msg) {
  const t = $('toast2d');
  t.textContent = msg;
  t.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove('show'), 6000);
}
const setStatus = (s) => { $('status2d').textContent = s; };
function showLoading(text) {
  $('loadingText2d').textContent = text;
  $('loading2d').classList.add('show');
}
const hideLoading = () => $('loading2d').classList.remove('show');

/* ------------------------------------------------------------------ file loading */
async function openFile(file) {
  if (!file) return;
  showLoading('Reading and rendering 2D drawing…');
  setStatus('Loading…');
  try {
    const fd = new FormData();
    fd.append('file', file);
    const r = await fetch('/api/2d/upload', { method: 'POST', body: fd });
    const data = await r.json();
    if (!r.ok) throw new Error(data.error || 'Could not load 2D file.');
    renderDocument(data);
  } catch (err) {
    toast(err.message);
    setStatus('Error');
  } finally {
    hideLoading();
    fileInput.value = '';
  }
}

function clearCanvas() {
  canvas.replaceChildren();
  svgEl = null;
  imgEl = null;
  baseVB = null;
  curVB = null;
  docData = null;
  coordsEl.classList.remove('show');
  stage.classList.remove('ready', 'panning');
}

function renderDocument(data) {
  clearCanvas();
  docData = data;
  $('fileName2d').textContent = data.name;
  $('empty2d').classList.add('hidden');
  stage.classList.add('ready');

  if (data.kind === 'dxf' || data.kind === 'svg') {
    canvas.innerHTML = data.svg;
    svgEl = canvas.querySelector('svg');
    if (svgEl) {
      svgEl.setAttribute('preserveAspectRatio', 'xMidYMid meet');
      const vb = (data.viewBox && data.viewBox.length === 4) ? data.viewBox : [0, 0, 1000, 1000];
      baseVB = [...vb];
      fitView();
    }
    if (data.transform) coordsEl.classList.add('show');
    const entRow = (data.info || []).find((r) => r.label === 'Total entities');
    setStatus(entRow ? `${entRow.value} entities · ${data.layers.length} layers` : 'Loaded');
  } else if (data.kind === 'image') {
    imgEl = document.createElement('img');
    imgEl.src = data.dataUrl;
    imgEl.alt = data.name;
    canvas.appendChild(imgEl);
    fitView();
    setStatus(`${data.width} × ${data.height} px`);
  }

  renderLayers(data.layers || []);
  renderInfo(data.info || [], data.entities || []);
}

/* ------------------------------------------------------------------ pan & zoom */
function applyViewBox() {
  if (!svgEl || !curVB) return;
  svgEl.setAttribute('viewBox', curVB.map((v) => v.toFixed(4)).join(' '));
}

function applyImgTransform() {
  if (!imgEl) return;
  imgEl.style.transform = `translate(${imgTf.x}px, ${imgTf.y}px) scale(${imgTf.scale})`;
}

function fitView() {
  if (!docData) return;
  if (svgEl && baseVB) {
    const sw = Math.max(stage.clientWidth, 1);
    const sh = Math.max(stage.clientHeight, 1);
    const [bx, by, bw, bh] = baseVB;
    const stageAspect = sw / sh;
    const boxAspect = bw / Math.max(bh, 1e-6);
    let vw = bw, vh = bh;
    if (boxAspect > stageAspect) {
      vh = bw / stageAspect;
    } else {
      vw = bh * stageAspect;
    }
    curVB = [bx - (vw - bw) / 2, by - (vh - bh) / 2, vw, vh];
    applyViewBox();
  } else if (imgEl) {
    const sw = Math.max(stage.clientWidth, 1);
    const sh = Math.max(stage.clientHeight, 1);
    const iw = docData.width || 1;
    const ih = docData.height || 1;
    const scale = Math.min((sw * 0.9) / iw, (sh * 0.9) / ih);
    imgTf = {
      scale,
      x: (sw - iw * scale) / 2,
      y: (sh - ih * scale) / 2,
    };
    canvas.style.display = 'block';
    imgEl.style.position = 'absolute';
    imgEl.style.left = '0';
    imgEl.style.top = '0';
    applyImgTransform();
  }
}

function zoomAt(clientX, clientY, factor) {
  if (!docData) return;
  const rect = stage.getBoundingClientRect();
  const fx = (clientX - rect.left) / Math.max(rect.width, 1);
  const fy = (clientY - rect.top) / Math.max(rect.height, 1);

  if (svgEl && curVB) {
    const [vx, vy, vw, vh] = curVB;
    const nw = vw * factor;
    const nh = vh * factor;
    if (baseVB && (nw < baseVB[2] * 1e-4 || nw > baseVB[2] * 500)) return;
    curVB = [
      vx + (vw - nw) * fx,
      vy + (vh - nh) * fy,
      nw,
      nh,
    ];
    applyViewBox();
  } else if (imgEl) {
    const px = clientX - rect.left;
    const py = clientY - rect.top;
    const nextScale = Math.min(Math.max(imgTf.scale / factor, 0.02), 100);
    const ratio = nextScale / imgTf.scale;
    imgTf.x = px - (px - imgTf.x) * ratio;
    imgTf.y = py - (py - imgTf.y) * ratio;
    imgTf.scale = nextScale;
    applyImgTransform();
  }
}

stage.addEventListener('wheel', (ev) => {
  if (!docData) return;
  ev.preventDefault();
  const factor = ev.deltaY > 0 ? 1.15 : 0.87;
  zoomAt(ev.clientX, ev.clientY, factor);
}, { passive: false });

stage.addEventListener('pointerdown', (ev) => {
  if (!docData || (ev.button !== 0 && ev.button !== 1)) return;
  ev.preventDefault();
  panState = {
    x: ev.clientX,
    y: ev.clientY,
    vb: curVB ? [...curVB] : null,
    img: { ...imgTf },
  };
  stage.classList.add('panning');
  stage.setPointerCapture(ev.pointerId);
});

stage.addEventListener('pointermove', (ev) => {
  if (docData && docData.transform && curVB) {
    const rect = stage.getBoundingClientRect();
    const fx = (ev.clientX - rect.left) / Math.max(rect.width, 1);
    const fy = (ev.clientY - rect.top) / Math.max(rect.height, 1);
    const svgX = curVB[0] + fx * curVB[2];
    const svgY = curVB[1] + fy * curVB[3];
    const t = docData.transform;
    const modelX = (svgX - t.tx) / t.sx;
    const modelY = (svgY - t.ty) / t.sy;
    const u = t.unit ? ` ${t.unit}` : '';
    coordsEl.textContent = `X: ${modelX.toFixed(2)}${u} , Y: ${modelY.toFixed(2)}${u}`;
  }

  if (!panState) return;
  const dx = ev.clientX - panState.x;
  const dy = ev.clientY - panState.y;
  if (svgEl && panState.vb) {
    const rect = stage.getBoundingClientRect();
    const scaleX = panState.vb[2] / Math.max(rect.width, 1);
    const scaleY = panState.vb[3] / Math.max(rect.height, 1);
    curVB = [
      panState.vb[0] - dx * scaleX,
      panState.vb[1] - dy * scaleY,
      panState.vb[2],
      panState.vb[3],
    ];
    applyViewBox();
  } else if (imgEl) {
    imgTf.x = panState.img.x + dx;
    imgTf.y = panState.img.y + dy;
    applyImgTransform();
  }
});

function endPan(ev) {
  if (!panState) return;
  panState = null;
  stage.classList.remove('panning');
  if (ev && stage.hasPointerCapture(ev.pointerId)) {
    stage.releasePointerCapture(ev.pointerId);
  }
}
stage.addEventListener('pointerup', endPan);
stage.addEventListener('pointercancel', endPan);
stage.addEventListener('dblclick', () => fitView());
new ResizeObserver(() => {
  if (docData && svgEl && curVB) {
    // Keep view centered when panel resizes
    const rect = stage.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const cx = curVB[0] + curVB[2] / 2;
    const cy = curVB[1] + curVB[3] / 2;
    const nextW = curVB[3] * (rect.width / rect.height);
    curVB = [cx - nextW / 2, cy - curVB[3] / 2, nextW, curVB[3]];
    applyViewBox();
  }
}).observe(stage);

/* ------------------------------------------------------------------ sidebar: layers & info */
function setLayerVisibility(layerName, visible) {
  if (!svgEl) return;
  const g = Array.from(svgEl.querySelectorAll('g[data-layer]'))
    .find((node) => node.getAttribute('data-layer') === layerName);
  if (g) g.style.display = visible ? '' : 'none';
}

function renderLayers(layers) {
  const box = $('layerList');
  box.replaceChildren();
  $('layerCount').textContent = String(layers.length);
  if (!layers.length) {
    box.appendChild(el('p', 'muted', 'No DXF layers in this file.'));
    return;
  }
  for (const l of layers) {
    const row = el('label', 'layer-row');
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = l.visible;
    cb.onchange = () => {
      l.visible = cb.checked;
      setLayerVisibility(l.name, cb.checked);
    };
    const sw = el('span', 'swatch');
    sw.style.background = l.color || '#ffffff';
    const name = el('span', 'lname', l.name);
    name.title = l.name;
    const cnt = el('span', 'lcount', String(l.count));
    row.append(cb, sw, name, cnt);
    box.appendChild(row);
  }
}

function setAllLayers(visible) {
  if (!docData || !docData.layers.length) return;
  docData.layers.forEach((l) => {
    l.visible = visible;
    setLayerVisibility(l.name, visible);
  });
  renderLayers(docData.layers);
}

function renderInfo(infoRows, entities) {
  const panel = $('infoPanel');
  panel.replaceChildren();
  if (!infoRows.length && !entities.length) {
    panel.appendChild(el('p', 'muted', 'No metadata available.'));
    return;
  }

  if (infoRows.length) {
    const card = el('div', 'info-card');
    card.appendChild(el('h3', '', 'Drawing Details'));
    const grid = el('div', 'info-rows');
    for (const r of infoRows) {
      grid.appendChild(el('span', 'k', r.label));
      grid.appendChild(el('span', 'v', r.value));
    }
    card.appendChild(grid);
    panel.appendChild(card);
  }

  if (entities.length) {
    const card = el('div', 'info-card');
    card.appendChild(el('h3', '', 'Entity Breakdown'));
    const grid = el('div', 'info-rows');
    for (const e of entities) {
      grid.appendChild(el('span', 'k', e.type));
      grid.appendChild(el('span', 'v', String(e.count)));
    }
    card.appendChild(grid);
    panel.appendChild(card);
  }
}

/* ------------------------------------------------------------------ wiring */
$('btnOpen2d').onclick = () => fileInput.click();
$('btnOpen2dEmpty').onclick = () => fileInput.click();
fileInput.onchange = () => openFile(fileInput.files[0]);
stage.addEventListener('dragover', (e) => e.preventDefault());
stage.addEventListener('drop', (e) => {
  e.preventDefault();
  openFile(e.dataTransfer.files[0]);
});

$('btnFit2d').onclick = fitView;
$('btnZoomIn2d').onclick = () => {
  const r = stage.getBoundingClientRect();
  zoomAt(r.left + r.width / 2, r.top + r.height / 2, 0.78);
};
$('btnZoomOut2d').onclick = () => {
  const r = stage.getBoundingClientRect();
  zoomAt(r.left + r.width / 2, r.top + r.height / 2, 1.28);
};
$('btnLayersAll').onclick = () => setAllLayers(true);
$('btnLayersNone').onclick = () => setAllLayers(false);

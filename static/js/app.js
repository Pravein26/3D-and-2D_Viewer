import * as THREE from 'three';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';

/* The browser only DISPLAYS the model. Every triangle carries the id of its
   exact B-rep face; measurements are requested from the server (Open CASCADE),
   which returns exact values. Coordinates are the model's own (Z up). */

const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
};

const COLORS = { A: 0x39b6ff, B: 0xff8f3f, OK: 0x3ddc97, DIM: 0xffd24a, HOVER: 0xbfe6ff };
const PART_COLORS = [0xb7c1cb, 0xc9b99f, 0xa3b9aa, 0xb9aecb, 0xc9a9a9, 0x9fb8c9];

/* ------------------------------------------------------------------ scene */
const viewerEl = $('viewer');
const stage = $('stage');
const renderer = new THREE.WebGLRenderer({ antialias: true });
renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
viewerEl.appendChild(renderer.domElement);

const scene = new THREE.Scene();
scene.background = new THREE.Color(0x20252b);
const camera = new THREE.PerspectiveCamera(40, 1, 0.1, 10000);
camera.up.set(0, 0, 1);                       // CAD convention: Z up
scene.add(camera);
scene.add(new THREE.HemisphereLight(0xffffff, 0x3a4048, 1.5));
const headlight = new THREE.DirectionalLight(0xffffff, 2.2);
headlight.position.set(0.4, 0.3, 1);
headlight.target.position.set(0, 0, -1);
camera.add(headlight, headlight.target);

const controls = new OrbitControls(camera, renderer.domElement);
controls.enableDamping = false;

let dirty = true;
const requestRender = () => { dirty = true; };
controls.addEventListener('change', requestRender);

const modelGroup = new THREE.Group();   // part meshes
const hlGroup = new THREE.Group();      // hover / pick / active highlights
const pendingGroup = new THREE.Group(); // markers for unfinished picks
scene.add(modelGroup, hlGroup, pendingGroup);

function resize() {
  const w = stage.clientWidth, h = stage.clientHeight;
  if (!w || !h) return;
  renderer.setSize(w, h, false);
  camera.aspect = w / h;
  camera.updateProjectionMatrix();
  requestRender();
}
new ResizeObserver(resize).observe(stage);
resize();

/* ------------------------------------------------------------------ state */
let model = null;
let tool = 'inspect';
let picks = [];
const results = [];
let resultSeq = 0;
let hoverFid = -1;
let hoverMesh = null;
let activeMesh = null;
let activeId = null;
const pickMeshes = [];

const TOOLS = {
  inspect: { name: 'Inspect face', steps: [{ need: 'any', hint: 'Click a face to inspect it.' }] },
  hole: { name: 'Hole diameter and depth', steps: [{ need: 'cylinder', hint: 'Click the wall of a hole.' }] },
  s2h: {
    name: 'Surface to hole',
    steps: [
      { need: 'plane', hint: 'Click the flat surface to measure from.' },
      { need: 'cylinder', hint: 'Now click the wall of the hole.' },
    ],
  },
  h2h: {
    name: 'Hole to hole',
    steps: [
      { need: 'cylinder', hint: 'Click the wall of hole A.' },
      { need: 'cylinder', hint: 'Now click the wall of hole B.' },
    ],
  },
  f2f: {
    name: 'Face to face',
    steps: [
      { need: 'any', hint: 'Click the first face.' },
      { need: 'any', hint: 'Now click the second face.' },
    ],
  },
  p2p: {
    name: 'Point to point',
    steps: [
      { need: 'any', hint: 'Click the first point.' },
      { need: 'any', hint: 'Now click the second point.' },
    ],
  },
};

/* ------------------------------------------------------------------ UI helpers */
let toastTimer = null;
function toast(msg) {
  const t = $('toast');
  t.textContent = msg;
  t.classList.add('show');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => t.classList.remove('show'), 6000);
}
const setStatus = (s) => { $('status').textContent = s; };
function showLoading(text) {
  $('loadingText').textContent = text;
  $('loading').classList.add('show');
}
const hideLoading = () => $('loading').classList.remove('show');

function updateHint() {
  const h = $('hint');
  if (!model) { h.classList.remove('show'); return; }
  const step = TOOLS[tool].steps[picks.length];
  h.textContent = `${TOOLS[tool].name}: ${step.hint}  (Esc cancels)`;
  h.classList.add('show');
}

/* ------------------------------------------------------------------ loading a model */
async function openFile(file) {
  if (!file) return;
  showLoading('Reading STEP file and tessellating…');
  setStatus('Loading…');
  try {
    const fd = new FormData();
    fd.append('file', file);
    const r = await fetch('/api/upload', { method: 'POST', body: fd });
    const meta = await r.json();
    if (!r.ok) throw new Error(meta.error || 'Upload failed.');
    showLoading('Downloading mesh…');
    const mr = await fetch(`/api/model/${meta.id}/mesh`);
    if (!mr.ok) throw new Error('Could not download the mesh.');
    buildModel(meta, await mr.arrayBuffer());
    setStatus(`${meta.faces.length} faces · ${meta.parts.length} part${meta.parts.length > 1 ? 's' : ''} · loaded in ${meta.loadSeconds}s`);
  } catch (e) {
    toast(e.message);
    setStatus('Error');
  } finally {
    hideLoading();
    $('fileInput').value = '';
  }
}

function disposeModel() {
  clearResults();
  resetPicks();
  clearHover();
  for (const m of [...modelGroup.children]) {
    m.traverse((o) => { o.geometry && o.geometry.dispose(); o.material && o.material.dispose(); });
    modelGroup.remove(m);
  }
  model = null;
}

function buildModel(meta, buf) {
  disposeModel();
  const L = meta.layout;
  const positions = new Float32Array(buf, L.positions.offset, L.positions.count);
  const normals = new Float32Array(buf, L.normals.offset, L.normals.count);
  const indices = new Uint32Array(buf, L.indices.offset, L.indices.count);
  const triFace = new Uint32Array(buf, L.tri_face.offset, L.tri_face.count);
  const edges = new Float32Array(buf, L.edges.offset, L.edges.count);

  const faceTris = Array.from({ length: meta.faces.length }, () => []);
  for (let t = 0; t < triFace.length; t++) faceTris[triFace[t]].push(t);

  const partMeshes = [];
  meta.partRanges.forEach((R, i) => {
    const g = new THREE.BufferGeometry();
    g.setAttribute('position', new THREE.BufferAttribute(positions.slice(R.vStart * 3, R.vEnd * 3), 3));
    g.setAttribute('normal', new THREE.BufferAttribute(normals.slice(R.vStart * 3, R.vEnd * 3), 3));
    const idx = new Uint32Array((R.tEnd - R.tStart) * 3);
    for (let k = 0; k < idx.length; k++) idx[k] = indices[R.tStart * 3 + k] - R.vStart;
    g.setIndex(new THREE.BufferAttribute(idx, 1));
    g.computeBoundingSphere();
    g.computeBoundingBox();
    const mat = new THREE.MeshStandardMaterial({
      color: PART_COLORS[i % PART_COLORS.length], metalness: 0.1, roughness: 0.6,
      side: THREE.DoubleSide, polygonOffset: true, polygonOffsetFactor: 1, polygonOffsetUnits: 1,
    });
    const mesh = new THREE.Mesh(g, mat);
    mesh.userData = { part: i, tStart: R.tStart };
    if (R.eEnd > R.eStart) {
      const eg = new THREE.BufferGeometry();
      eg.setAttribute('position', new THREE.BufferAttribute(edges.slice(R.eStart, R.eEnd), 3));
      mesh.add(new THREE.LineSegments(eg, new THREE.LineBasicMaterial({ color: 0x0c0e11 })));
    }
    modelGroup.add(mesh);
    partMeshes.push(mesh);
  });

  const bb = meta.bbox;
  const center = new THREE.Vector3(
    (bb.min[0] + bb.max[0]) / 2, (bb.min[1] + bb.max[1]) / 2, (bb.min[2] + bb.max[2]) / 2);
  model = { id: meta.id, meta, positions, indices, triFace, faceTris, partMeshes, center, diag: bb.diag };

  $('fileName').textContent = meta.name;
  $('empty').classList.add('hidden');
  viewerEl.classList.add('pick');
  renderPartList();
  setView('iso');
  updateHint();
}

/* ------------------------------------------------------------------ views */
function setView(name) {
  if (!model) return;
  const dirs = {
    iso: [1, -1, 0.8], top: [0, -0.001, 1], front: [0, -1, 0.001], right: [1, 0, 0.001], fit: null,
  };
  let dir;
  if (name === 'fit') dir = camera.position.clone().sub(controls.target).normalize();
  else dir = new THREE.Vector3(...dirs[name]).normalize();
  const dist = model.diag * 1.15;
  camera.near = model.diag / 500;
  camera.far = model.diag * 60;
  camera.updateProjectionMatrix();
  controls.target.copy(model.center);
  camera.position.copy(model.center).addScaledVector(dir, dist);
  camera.lookAt(model.center);
  controls.update();
  requestRender();
}

/* ------------------------------------------------------------------ highlights */
function faceMesh(fids, color, opacity) {
  let tris = 0;
  for (const f of fids) tris += model.faceTris[f].length;
  const pos = new Float32Array(tris * 9);
  let o = 0;
  for (const f of fids) {
    for (const t of model.faceTris[f]) {
      for (let k = 0; k < 3; k++) {
        const vi = model.indices[t * 3 + k] * 3;
        pos[o++] = model.positions[vi];
        pos[o++] = model.positions[vi + 1];
        pos[o++] = model.positions[vi + 2];
      }
    }
  }
  const g = new THREE.BufferGeometry();
  g.setAttribute('position', new THREE.BufferAttribute(pos, 3));
  const m = new THREE.Mesh(g, new THREE.MeshBasicMaterial({
    color, transparent: true, opacity, side: THREE.DoubleSide, depthWrite: false,
    polygonOffset: true, polygonOffsetFactor: -2, polygonOffsetUnits: -2,
  }));
  m.renderOrder = 5;
  hlGroup.add(m);
  return m;
}

function disposeMesh(m) {
  if (!m) return;
  hlGroup.remove(m);
  pendingGroup.remove(m);
  m.geometry.dispose();
  m.material.dispose();
}

function clearHover() {
  disposeMesh(hoverMesh);
  hoverMesh = null;
  hoverFid = -1;
  requestRender();
}

function setActiveHighlight(faceIds) {
  disposeMesh(activeMesh);
  activeMesh = faceIds && faceIds.length ? faceMesh(faceIds, COLORS.OK, 0.45) : null;
  requestRender();
}

/* ------------------------------------------------------------------ picking */
const raycaster = new THREE.Raycaster();
const ndc = new THREE.Vector2();

function pickAt(ev) {
  if (!model) return null;
  const rect = renderer.domElement.getBoundingClientRect();
  ndc.set(((ev.clientX - rect.left) / rect.width) * 2 - 1, -((ev.clientY - rect.top) / rect.height) * 2 + 1);
  raycaster.setFromCamera(ndc, camera);
  const meshes = model.partMeshes.filter((m) => m.visible);
  const hits = raycaster.intersectObjects(meshes, false);
  if (!hits.length) return null;
  const h = hits[0];
  const fid = model.triFace[h.object.userData.tStart + h.faceIndex];
  const worldPerPx = (2 * h.distance * Math.tan(THREE.MathUtils.degToRad(camera.fov / 2))) / rect.height;
  return { fid, point: h.point.clone(), snapTol: worldPerPx * 8 };
}

let moveEv = null;
renderer.domElement.addEventListener('pointermove', (ev) => {
  if (ev.buttons) return;                       // orbiting
  if (!moveEv) requestAnimationFrame(processHover);
  moveEv = ev;
});
renderer.domElement.addEventListener('pointerleave', clearHover);

function processHover() {
  const ev = moveEv;
  moveEv = null;
  if (!ev || !model) return;
  const hit = pickAt(ev);
  const fid = hit ? hit.fid : -1;
  if (fid === hoverFid) return;
  disposeMesh(hoverMesh);
  hoverMesh = fid >= 0 ? faceMesh([fid], COLORS.HOVER, 0.28) : null;
  hoverFid = fid;
  requestRender();
}

let down = null;
renderer.domElement.addEventListener('pointerdown', (ev) => { down = { x: ev.clientX, y: ev.clientY }; });
renderer.domElement.addEventListener('pointerup', (ev) => {
  if (!down || ev.button !== 0) return;
  const moved = Math.hypot(ev.clientX - down.x, ev.clientY - down.y);
  down = null;
  if (moved < 5) handleClick(ev);
});

/* ------------------------------------------------------------------ measuring */
function resetPicks() {
  picks = [];
  for (const m of pickMeshes.splice(0)) { disposeMesh(m); }
  for (const c of [...pendingGroup.children]) {
    pendingGroup.remove(c);
    c.geometry.dispose();
    c.material.dispose();
  }
  updateHint();
  requestRender();
}

function handleClick(ev) {
  if (!model) return;
  const hit = pickAt(ev);
  if (!hit) return;
  const step = TOOLS[tool].steps[picks.length];
  const type = model.meta.faces[hit.fid].type;
  if (step.need !== 'any' && type !== step.need) {
    const want = step.need === 'plane' ? 'a flat face' : 'the cylindrical wall of a hole';
    toast(`That face is ${type === 'other' ? 'a freeform surface' : 'a ' + type}. ${step.hint} (Needs ${want}.)`);
    return;
  }
  picks.push(hit);
  const color = picks.length === 1 ? COLORS.A : COLORS.B;
  pickMeshes.push(faceMesh([hit.fid], color, 0.5));
  addMarker(hit.point, color, pendingGroup);
  requestRender();
  if (picks.length < TOOLS[tool].steps.length) { updateHint(); return; }
  submit();
}

function addMarker(p, color, group) {
  const s = model.diag * 0.006;
  const m = new THREE.Mesh(new THREE.SphereGeometry(s, 14, 10),
    new THREE.MeshBasicMaterial({ color, depthTest: false, transparent: true }));
  m.position.copy(p);
  m.renderOrder = 20;
  group.add(m);
}

async function submit() {
  const p = picks;
  let req;
  switch (tool) {
    case 'inspect': req = { type: 'face_info', face: p[0].fid }; break;
    case 'hole': req = { type: 'hole', face: p[0].fid }; break;
    case 's2h': req = { type: 'surface_hole', surface: p[0].fid, hole: p[1].fid }; break;
    case 'h2h': req = { type: 'hole_hole', a: p[0].fid, b: p[1].fid }; break;
    case 'f2f': req = { type: 'face_face', a: p[0].fid, b: p[1].fid }; break;
    case 'p2p':
      req = { type: 'point_point', picks: p.map((q) => ({ face: q.fid, point: q.point.toArray(), tol: q.snapTol })) };
      break;
  }
  setStatus('Measuring…');
  try {
    const r = await fetch(`/api/model/${model.id}/measure`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(req),
    });
    const data = await r.json();
    if (!r.ok) throw new Error(data.error || 'Measurement failed.');
    addResult(data);
    setStatus('Ready');
  } catch (e) {
    toast(e.message);
    setStatus('Error');
  } finally {
    resetPicks();
  }
}

/* ------------------------------------------------------------------ results */
const fmt = (n) => Number(n).toFixed(4);

function circlePoints(center, normal, radius, n = 72) {
  const c = new THREE.Vector3(...center);
  const nv = new THREE.Vector3(...normal).normalize();
  const ref = Math.abs(nv.z) < 0.9 ? new THREE.Vector3(0, 0, 1) : new THREE.Vector3(1, 0, 0);
  const u = ref.clone().cross(nv).normalize();
  const v = nv.clone().cross(u);
  const pts = [];
  for (let i = 0; i < n; i++) {
    const a = (i / n) * Math.PI * 2;
    pts.push(c.clone().addScaledVector(u, Math.cos(a) * radius).addScaledVector(v, Math.sin(a) * radius));
  }
  return pts;
}

function addResult(data) {
  const group = new THREE.Group();
  const labels = [];
  const d = data.draw || {};
  const diag = model.diag;
  const isDiameter = data.primary && data.primary[0] === 'Diameter';

  for (const s of d.segments || []) {
    const a = new THREE.Vector3(...s.a), b = new THREE.Vector3(...s.b);
    const g = new THREE.BufferGeometry().setFromPoints([a, b]);
    let line;
    if (s.kind === 'axis') {
      line = new THREE.Line(g, new THREE.LineDashedMaterial({
        color: COLORS.OK, dashSize: diag * 0.012, gapSize: diag * 0.006, depthTest: false, transparent: true }));
      line.computeLineDistances();
    } else {
      line = new THREE.Line(g, new THREE.LineBasicMaterial({ color: COLORS.DIM, depthTest: false, transparent: true }));
      labels.push({ pos: a.clone().add(b).multiplyScalar(0.5), text: `${fmt(a.distanceTo(b))}` });
    }
    line.renderOrder = 15;
    group.add(line);
  }
  for (const r of d.rings || []) {
    const ring = new THREE.LineLoop(
      new THREE.BufferGeometry().setFromPoints(circlePoints(r.center, r.normal, r.radius)),
      new THREE.LineBasicMaterial({ color: COLORS.OK, depthTest: false, transparent: true }));
    ring.renderOrder = 15;
    group.add(ring);
    if (isDiameter) labels.push({ pos: new THREE.Vector3(...r.center), text: `Ø${fmt(2 * r.radius)}` });
  }
  for (const p of d.points || []) addMarker(new THREE.Vector3(...p), COLORS.DIM, group);
  scene.add(group);

  const rec = { id: ++resultSeq, data, group, labels: [] };
  for (const l of labels) {
    const div = el('div', 'dim-label', l.text);
    $('labels').appendChild(div);
    rec.labels.push({ el: div, pos: l.pos });
  }
  results.unshift(rec);
  activate(rec.id);
  renderResults();
  requestRender();
}

function activate(id) {
  activeId = id;
  const rec = results.find((r) => r.id === id);
  setActiveHighlight(rec ? rec.data.draw.faces : []);
  renderResults();
}

function removeResult(id) {
  const i = results.findIndex((r) => r.id === id);
  if (i < 0) return;
  const rec = results[i];
  scene.remove(rec.group);
  rec.group.traverse((o) => { o.geometry && o.geometry.dispose(); o.material && o.material.dispose(); });
  rec.labels.forEach((l) => l.el.remove());
  results.splice(i, 1);
  if (activeId === id) { activeId = null; setActiveHighlight([]); }
  renderResults();
  requestRender();
}

function clearResults() {
  [...results].forEach((r) => removeResult(r.id));
}

function resultText(rec) {
  const d = rec.data;
  const lines = [d.title];
  if (d.primary) lines.push(`${d.primary[0]}: ${fmt(d.primary[1])} ${d.primary[2]}`);
  d.rows.forEach((r) => lines.push(`${r.label}: ${r.value}`));
  return lines.join('\n');
}

function renderResults() {
  const box = $('results');
  box.replaceChildren();
  $('resultCount').textContent = String(results.length);
  if (!results.length) {
    box.appendChild(el('p', 'muted',
      'Results appear here. Values are computed on the exact B-rep, in the units of the STEP file (millimetres).'));
    return;
  }
  for (const rec of results) {
    const d = rec.data;
    const card = el('div', 'result' + (rec.id === activeId ? ' active' : ''));
    const head = el('div', 'result-head');
    head.appendChild(el('span', 'result-title', d.title));
    const actions = el('div', 'result-actions');
    const bShow = el('button', '', 'Show');
    bShow.onclick = () => activate(rec.id);
    const bCopy = el('button', '', 'Copy');
    bCopy.onclick = async () => {
      try { await navigator.clipboard.writeText(resultText(rec)); bCopy.textContent = 'Copied'; }
      catch { toast('Copy is not available in this browser context.'); }
    };
    const bDel = el('button', '', 'Delete');
    bDel.onclick = () => removeResult(rec.id);
    actions.append(bShow, bCopy, bDel);
    head.appendChild(actions);
    card.appendChild(head);
    if (d.primary) {
      const pv = el('div', 'primary-val');
      pv.appendChild(el('span', 'lbl', d.primary[0]));
      pv.appendChild(el('span', 'num', fmt(d.primary[1])));
      pv.appendChild(el('span', 'unit', d.primary[2]));
      card.appendChild(pv);
    }
    const rows = el('div', 'rows');
    for (const r of d.rows) {
      rows.appendChild(el('span', 'k', r.label));
      rows.appendChild(el('span', 'v', r.value));
    }
    card.appendChild(rows);
    box.appendChild(card);
  }
}

/* ------------------------------------------------------------------ parts list */
function renderPartList() {
  const box = $('partList');
  box.replaceChildren();
  $('partCount').textContent = String(model.meta.parts.length);
  model.meta.parts.forEach((p, i) => {
    const row = el('label', 'part-row');
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = true;
    cb.onchange = () => { model.partMeshes[i].visible = cb.checked; requestRender(); };
    const sw = el('span', 'swatch');
    sw.style.background = '#' + PART_COLORS[i % PART_COLORS.length].toString(16).padStart(6, '0');
    row.append(cb, sw, el('span', '', `${p.name} (${p.faces.length} faces)`));
    box.appendChild(row);
  });
}

/* ------------------------------------------------------------------ labels + render loop */
const tmp = new THREE.Vector3();
function updateLabels() {
  const w = stage.clientWidth, h = stage.clientHeight;
  for (const rec of results) {
    for (const l of rec.labels) {
      tmp.copy(l.pos).project(camera);
      const visible = tmp.z < 1 && tmp.z > -1;
      l.el.style.display = visible ? 'block' : 'none';
      if (visible) {
        l.el.style.left = `${(tmp.x * 0.5 + 0.5) * w}px`;
        l.el.style.top = `${(-tmp.y * 0.5 + 0.5) * h}px`;
      }
    }
  }
}

function loop() {
  requestAnimationFrame(loop);
  if (!dirty) return;
  dirty = false;
  renderer.render(scene, camera);
  updateLabels();
}
loop();

/* ------------------------------------------------------------------ wiring */
const fileInput = $('fileInput');
$('btnOpen').onclick = () => fileInput.click();
$('btnOpen2').onclick = () => fileInput.click();
fileInput.onchange = () => openFile(fileInput.files[0]);
stage.addEventListener('dragover', (e) => e.preventDefault());
stage.addEventListener('drop', (e) => { e.preventDefault(); openFile(e.dataTransfer.files[0]); });

document.querySelectorAll('.tool[data-tool]').forEach((b) => {
  b.onclick = () => {
    tool = b.dataset.tool;
    document.querySelectorAll('.tool[data-tool]').forEach((x) => x.classList.toggle('active', x === b));
    resetPicks();
  };
});
$('btnClear').onclick = () => { clearResults(); resetPicks(); };
document.querySelectorAll('[data-view]').forEach((b) => { b.onclick = () => setView(b.dataset.view); });
window.addEventListener('keydown', (e) => { if (e.key === 'Escape') resetPicks(); });

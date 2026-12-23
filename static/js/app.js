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
const PART_COLORS = [0xd0dce8, 0xe6c88f, 0x9edbb9, 0xd1b5ec, 0xeeaaaa, 0x9fd6eb];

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
scene.add(new THREE.HemisphereLight(0xffffff, 0x3a4048, 2.1));
const headlight = new THREE.DirectionalLight(0xffffff, 3.1);
headlight.position.set(0.4, 0.3, 1);
headlight.target.position.set(0, 0, -1);
camera.add(headlight, headlight.target);

const controls = new OrbitControls(camera, renderer.domElement);
controls.enableDamping = true;
controls.dampingFactor = 0.06;
controls.autoRotate = false;
controls.enableZoom = false;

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
const undoStack = [];
const MAX_UNDO = 40;
let partCheckboxes = [];
let measureMode = 'faces';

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
  pitch: {
    name: 'Find pitch',
    steps: [
      { need: 'cylinder', hint: 'Click the wall of the first hole.' },
      { need: 'cylinder', hint: 'Now click the wall of the second hole.' },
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
  if (measureMode === 'parts') {
    h.textContent = 'Parts mode: click a part to isolate it and check its X, Y, and Z dimensions.';
    h.classList.add('show');
    return;
  }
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
  hideCtxMenu();
  undoStack.length = 0;
  partCheckboxes = [];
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
      color: displayPartColor(meta.parts[i].color, PART_COLORS[i % PART_COLORS.length]), metalness: 0.05, roughness: 0.42,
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

function displayPartColor(source, fallback) {
  const c = new THREE.Color(fallback);
  if (Array.isArray(source) && source.length === 3 && source.every(Number.isFinite)) {
    // Preserve the STEP/XCAF hue but lift it slightly for the dark CAD viewport.
    c.setRGB(source[0], source[1], source[2]);
    const hsl = {};
    c.getHSL(hsl);
    c.setHSL(hsl.h, Math.min(1, hsl.s * 1.08), Math.min(0.78, hsl.l + 0.10));
  }
  return c;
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
  camera.near = Math.max(0.01, model.diag / 5000);
  camera.far = model.diag * 60;
  camera.updateProjectionMatrix();
  controls.target.copy(model.center);
  controls.minDistance = Math.max(model.diag * 0.002, 0.01);
  controls.maxDistance = model.diag * 30;
  camera.position.copy(model.center).addScaledVector(dir, dist);
  camera.lookAt(model.center);
  const wasDamping = controls.enableDamping;
  controls.enableDamping = false;
  controls.update();
  controls.enableDamping = wasDamping;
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
  return { fid, part: h.object.userData.part, point: h.point.clone(), snapTol: worldPerPx * 8 };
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
  const hoverKey = hit && measureMode === 'parts' ? -(hit.part + 2) : fid;
  if (hoverKey === hoverFid) return;
  disposeMesh(hoverMesh);
  hoverMesh = fid >= 0 ? faceMesh(measureMode === 'parts' ? model.meta.parts[hit.part].faces : [fid], COLORS.HOVER, 0.28) : null;
  hoverFid = hoverKey;
  requestRender();
}

let down = null;
let rightDown = null;
renderer.domElement.addEventListener('pointerdown', (ev) => {
  if (ev.button === 0) down = { x: ev.clientX, y: ev.clientY };
  else if (ev.button === 2) rightDown = { x: ev.clientX, y: ev.clientY };
});
renderer.domElement.addEventListener('pointerup', (ev) => {
  if (!down || ev.button !== 0) return;
  const moved = Math.hypot(ev.clientX - down.x, ev.clientY - down.y);
  down = null;
  if (moved < 5) handleClick(ev);
});

/* ------------------------------------------------------------------ smart zoom toward cursor */
function onWheel(ev) {
  ev.preventDefault();
  if (!model) return;
  const rect = renderer.domElement.getBoundingClientRect();
  ndc.set(((ev.clientX - rect.left) / rect.width) * 2 - 1, -((ev.clientY - rect.top) / rect.height) * 2 + 1);
  raycaster.setFromCamera(ndc, camera);

  let targetPoint = null;
  const meshes = model.partMeshes.filter((m) => m.visible);
  const hits = raycaster.intersectObjects(meshes, false);

  if (hits.length > 0) {
    targetPoint = hits[0].point.clone();
  } else {
    const plane = new THREE.Plane().setFromNormalAndCoplanarPoint(
      camera.getWorldDirection(new THREE.Vector3()).negate(),
      controls.target
    );
    targetPoint = new THREE.Vector3();
    if (!raycaster.ray.intersectPlane(plane, targetPoint)) {
      targetPoint = controls.target.clone();
    }
  }

  const factor = ev.deltaY > 0 ? 1.12 : 0.88;
  const offset = camera.position.clone().sub(targetPoint);
  offset.multiplyScalar(factor);
  camera.position.copy(targetPoint).add(offset);

  const targetOffset = controls.target.clone().sub(targetPoint);
  targetOffset.multiplyScalar(factor);
  controls.target.copy(targetPoint).add(targetOffset);
  controls.update();
  requestRender();
}
renderer.domElement.addEventListener('wheel', onWheel, { passive: false });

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
  if (measureMode === 'parts') {
    inspectPart(hit.part);
    return;
  }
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
    case 'pitch': req = { type: 'pitch', a: p[0].fid, b: p[1].fid }; break;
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

async function inspectPart(partIdx) {
  if (!model || !Number.isInteger(partIdx) || !model.meta.parts[partIdx]) return;
  const part = model.meta.parts[partIdx];
  changeVisibility(`inspect ${part.name}`, () => {
    model.partMeshes.forEach((mesh, i) => { mesh.visible = i === partIdx; });
  });
  clearHover();
  setActiveHighlight(part.faces);
  setStatus('Checking part dimensions…');
  try {
    const r = await fetch(`/api/model/${model.id}/measure`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ type: 'part_info', part: partIdx }),
    });
    const data = await r.json();
    if (!r.ok) throw new Error(data.error || 'Part measurement failed.');
    addResult(data);
    setStatus(`Showing ${part.name}`);
  } catch (e) {
    toast(e.message);
    setStatus('Error');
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

/* ------------------------------------------------------------------ parts list & visibility */
function syncPartCheckboxes() {
  if (!model) return;
  model.partMeshes.forEach((m, i) => {
    if (partCheckboxes[i]) partCheckboxes[i].checked = m.visible;
  });
}

function changeVisibility(label, mutate) {
  if (!model || !model.partMeshes.length) return false;
  const before = model.partMeshes.map((m) => m.visible);
  mutate();
  if (!model.partMeshes.some((m, i) => m.visible !== before[i])) return false;

  undoStack.push({ label, vis: before });
  if (undoStack.length > MAX_UNDO) undoStack.shift();

  clearHover();
  syncPartCheckboxes();
  requestRender();
  return true;
}

function undoVisibility() {
  const action = undoStack.pop();
  if (!action || !model || action.vis.length !== model.partMeshes.length) {
    setStatus('Nothing to undo');
    return;
  }
  model.partMeshes.forEach((m, i) => { m.visible = !!action.vis[i]; });
  clearHover();
  syncPartCheckboxes();
  requestRender();
  setStatus(`Undo: ${action.label}`);
}

function renderPartList() {
  const box = $('partList');
  box.replaceChildren();
  partCheckboxes = [];
  $('partCount').textContent = String(model.meta.parts.length);
  model.meta.parts.forEach((p, i) => {
    const row = el('label', 'part-row');
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = model.partMeshes[i].visible;
    cb.onchange = () => {
      const next = cb.checked;
      cb.checked = !next; // let changeVisibility set final state & record undo
      changeVisibility(next ? `show ${p.name}` : `hide ${p.name}`, () => {
        model.partMeshes[i].visible = next;
      });
    };
    partCheckboxes.push(cb);
    const sw = el('span', 'swatch');
    sw.style.background = '#' + displayPartColor(p.color, PART_COLORS[i % PART_COLORS.length]).getHexString();
    row.append(cb, sw, el('span', '', `${p.name} (${p.faces.length} faces)`));
    box.appendChild(row);
  });
}

/* ------------------------------------------------------------------ right-click context menu */
const ctxMenu = $('ctxMenu');
const ctxHide = $('ctxHide');
const ctxShowOnly = $('ctxShowOnly');
const ctxExportPart = $('ctxExportPart');
let ctxPartIdx = -1;

const exportModal = $('exportModal');
const exportTitle = $('exportTitle');
const exportSub = $('exportSub');
const exportMsg = $('exportMsg');
const exportOut = $('exportOut');
const btnExportClose = $('btnExportClose');
const btnExportCancel = $('btnExportCancel');
const btnExportConvert = $('btnExportConvert');
let exportPartIdx = -1;
let exportBusy = false;
let exportUrl = null;

function hideCtxMenu() {
  ctxMenu.classList.remove('open');
  ctxPartIdx = -1;
}

function showCtxMenu(clientX, clientY, partIdx) {
  ctxPartIdx = partIdx;
  ctxMenu.classList.add('open');
  const w = ctxMenu.offsetWidth;
  const h = ctxMenu.offsetHeight;
  const x = Math.min(clientX, window.innerWidth - w - 4);
  const y = Math.min(clientY, window.innerHeight - h - 4);
  ctxMenu.style.left = Math.max(0, x) + 'px';
  ctxMenu.style.top = Math.max(0, y) + 'px';
}

renderer.domElement.addEventListener('contextmenu', (ev) => {
  ev.preventDefault();
  const moved = rightDown ? Math.hypot(ev.clientX - rightDown.x, ev.clientY - rightDown.y) : 0;
  rightDown = null;
  if (moved >= 5 || !model) { hideCtxMenu(); return; }

  const rect = renderer.domElement.getBoundingClientRect();
  ndc.set(((ev.clientX - rect.left) / rect.width) * 2 - 1, -((ev.clientY - rect.top) / rect.height) * 2 + 1);
  raycaster.setFromCamera(ndc, camera);
  const meshes = model.partMeshes.filter((m) => m.visible);
  const hits = raycaster.intersectObjects(meshes, false);
  if (!hits.length) { hideCtxMenu(); return; }

  const partIdx = hits[0].object.userData.part;
  if (partIdx === undefined || partIdx < 0) { hideCtxMenu(); return; }
  showCtxMenu(ev.clientX, ev.clientY, partIdx);
});

document.addEventListener('pointerdown', (ev) => {
  if (!ctxMenu.contains(ev.target)) hideCtxMenu();
});
document.addEventListener('wheel', hideCtxMenu, { passive: true });

ctxHide.onclick = (ev) => {
  ev.stopPropagation();
  if (model && ctxPartIdx >= 0 && model.partMeshes[ctxPartIdx]) {
    const idx = ctxPartIdx;
    const name = model.meta.parts[idx].name;
    changeVisibility('hide this part', () => {
      model.partMeshes[idx].visible = false;
    });
    setStatus(`Hidden: ${name}`);
  }
  hideCtxMenu();
};

ctxShowOnly.onclick = (ev) => {
  ev.stopPropagation();
  if (model && ctxPartIdx >= 0 && model.partMeshes[ctxPartIdx]) {
    const keep = ctxPartIdx;
    const name = model.meta.parts[keep].name;
    changeVisibility('show only this part', () => {
      model.partMeshes.forEach((m, i) => { m.visible = i === keep; });
    });
    setStatus(`Showing only: ${name}`);
  }
  hideCtxMenu();
};

function openExportModal(partIdx) {
  if (!model || !model.meta.parts[partIdx]) return;
  exportPartIdx = partIdx;
  const part = model.meta.parts[partIdx];
  exportTitle.textContent = `Export ${part.name}`;
  exportSub.textContent = `Convert and download only ${part.name} (${part.faces.length} faces) from ${model.meta.name}.`;
  exportMsg.className = 'modal-msg';
  exportMsg.textContent = '';
  exportOut.replaceChildren();
  if (exportUrl) { URL.revokeObjectURL(exportUrl); exportUrl = null; }
  btnExportConvert.disabled = false;
  exportModal.hidden = false;
}

function closeExportModal() {
  if (exportBusy) return;
  exportModal.hidden = true;
  exportPartIdx = -1;
  if (exportUrl) { URL.revokeObjectURL(exportUrl); exportUrl = null; }
}

ctxExportPart.onclick = (ev) => {
  ev.stopPropagation();
  const idx = ctxPartIdx;
  hideCtxMenu();
  openExportModal(idx);
};

btnExportClose.onclick = closeExportModal;
btnExportCancel.onclick = closeExportModal;
exportModal.addEventListener('click', (ev) => {
  if (ev.target === exportModal) closeExportModal();
});

btnExportConvert.onclick = async () => {
  if (exportBusy || !model || exportPartIdx < 0) return;
  const modeEl = document.querySelector('input[name="exportMode"]:checked');
  const mode = modeEl ? modeEl.value : 'iges';
  exportBusy = true;
  btnExportConvert.disabled = true;
  btnExportCancel.disabled = true;
  exportOut.replaceChildren();
  if (exportUrl) { URL.revokeObjectURL(exportUrl); exportUrl = null; }
  exportMsg.className = 'modal-msg';
  exportMsg.textContent = 'Converting selected part…';
  setStatus('Converting part…');

  try {
    const r = await fetch(`/api/model/${model.id}/export_part`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ part: exportPartIdx, mode }),
    });
    if (!r.ok) {
      let errMsg = 'Export failed.';
      try { errMsg = (await r.json()).error || errMsg; } catch {}
      throw new Error(errMsg);
    }
    const blob = await r.blob();
    const cd = r.headers.get('Content-Disposition') || '';
    const filename = cd.match(/filename="?([^";]+)/)?.[1] || `part_${exportPartIdx + 1}`;
    exportUrl = URL.createObjectURL(blob);

    const a = document.createElement('a');
    a.href = exportUrl;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();

    const dlLink = document.createElement('a');
    dlLink.href = exportUrl;
    dlLink.download = filename;
    dlLink.textContent = `Download ${filename} again`;
    exportOut.appendChild(dlLink);

    exportMsg.className = 'modal-msg ok';
    exportMsg.textContent = `Done — downloaded ${filename}`;
    setStatus(`Exported ${filename}`);
  } catch (err) {
    exportMsg.className = 'modal-msg er';
    exportMsg.textContent = err.message;
    setStatus('Error');
  } finally {
    exportBusy = false;
    btnExportConvert.disabled = false;
    btnExportCancel.disabled = false;
  }
};

$('btnShowAll').onclick = () => {
  if (!model) return;
  if (changeVisibility('show all parts', () => {
    model.partMeshes.forEach((m) => { m.visible = true; });
  })) {
    setStatus('All parts shown');
  }
};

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
  if (controls.update()) dirty = true;
  if (!dirty) return;
  dirty = false;
  renderer.render(scene, camera);
  updateLabels();
}
loop();

function setMeasureMode(nextMode) {
  measureMode = nextMode;
  const parts = measureMode === 'parts';
  $('measureMode').checked = parts;
  $('measureMode').setAttribute('aria-label', parts ? 'Measure by parts' : 'Measure by faces');
  $('modeHelp').textContent = parts
    ? 'Parts: click one part to isolate it and show its global X, Y, and Z distances.'
    : 'Faces: use the measurement tools to inspect exact B-rep faces.';
  document.querySelectorAll('.tool[data-tool]').forEach((button) => {
    button.classList.toggle('mode-disabled', parts);
    button.setAttribute('aria-disabled', String(parts));
  });
  resetPicks();
  clearHover();
}

/* ------------------------------------------------------------------ wiring */
const fileInput = $('fileInput');
$('btnOpen').onclick = () => fileInput.click();
$('btnOpen2').onclick = () => fileInput.click();
fileInput.onchange = () => openFile(fileInput.files[0]);
stage.addEventListener('dragover', (e) => e.preventDefault());
stage.addEventListener('drop', (e) => { e.preventDefault(); openFile(e.dataTransfer.files[0]); });

document.querySelectorAll('.tool[data-tool]').forEach((b) => {
  b.onclick = () => {
    if (measureMode === 'parts') {
      toast('Switch to Faces mode to use face measurement tools.');
      return;
    }
    tool = b.dataset.tool;
    document.querySelectorAll('.tool[data-tool]').forEach((x) => x.classList.toggle('active', x === b));
    resetPicks();
  };
});
$('measureMode').onchange = (ev) => setMeasureMode(ev.target.checked ? 'parts' : 'faces');
$('btnClear').onclick = () => { clearResults(); resetPicks(); };
document.querySelectorAll('[data-view]').forEach((b) => { b.onclick = () => setView(b.dataset.view); });
window.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') {
    if (!exportModal.hidden) closeExportModal();
    else if (ctxMenu.classList.contains('open')) hideCtxMenu();
    else resetPicks();
    return;
  }
  if ((e.ctrlKey || e.metaKey) && (e.key || '').toLowerCase() === 'z' && !e.shiftKey) {
    const t = e.target;
    if (t && (t.tagName === 'INPUT' || t.tagName === 'TEXTAREA' || t.isContentEditable)) return;
    e.preventDefault();
    undoVisibility();
  }
});

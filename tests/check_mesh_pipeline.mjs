// Verifies, outside the browser, that the mesh blob sent by the server is
// decoded correctly and that ray picking resolves to the right B-rep face.
// Usage (server running):  node tests/check_mesh_pipeline.mjs [http://127.0.0.1:5001]
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import * as THREE from '../static/vendor/three/three.module.js';

const base = process.argv[2] || 'http://127.0.0.1:5001';
const here = path.dirname(fileURLToPath(import.meta.url));
const step = fs.readFileSync(path.join(here, '..', 'samples', 'test_block.step'));
const fd = new FormData();
fd.append('file', new Blob([step]), 'test_block.step');
const meta = await (await fetch(`${base}/api/upload`, { method: 'POST', body: fd })).json();
const buf = await (await fetch(`${base}/api/model/${meta.id}/mesh`)).arrayBuffer();

let fails = 0;
const check = (name, ok) => { console.log(`${ok ? 'PASS' : 'FAIL'}  ${name}`); fails += !ok; };

const L = meta.layout;
const positions = new Float32Array(buf, L.positions.offset, L.positions.count);
const normals = new Float32Array(buf, L.normals.offset, L.normals.count);
const indices = new Uint32Array(buf, L.indices.offset, L.indices.count);
const triFace = new Uint32Array(buf, L.tri_face.offset, L.tri_face.count);
check('triangle count matches face map', indices.length === triFace.length * 3);
check('normals match positions', normals.length === positions.length);
let maxIdx = 0; for (const i of indices) maxIdx = Math.max(maxIdx, i);
check('indices reference valid vertices', maxIdx < positions.length / 3);
let badN = 0;
for (let i = 0; i < normals.length; i += 3) {
  const l = Math.hypot(normals[i], normals[i + 1], normals[i + 2]);
  if (Math.abs(l - 1) > 1e-3) badN++;
}
check('all vertex normals are unit length', badN === 0);

// build the same geometry the viewer builds
const R = meta.partRanges[0];
const g = new THREE.BufferGeometry();
g.setAttribute('position', new THREE.BufferAttribute(positions.slice(R.vStart * 3, R.vEnd * 3), 3));
const idx = new Uint32Array((R.tEnd - R.tStart) * 3);
for (let k = 0; k < idx.length; k++) idx[k] = indices[R.tStart * 3 + k] - R.vStart;
g.setIndex(new THREE.BufferAttribute(idx, 1));
const mesh = new THREE.Mesh(g, new THREE.MeshBasicMaterial({ side: THREE.DoubleSide }));
mesh.userData.tStart = R.tStart;
mesh.updateMatrixWorld(true);

const faceAt = (origin, dir) => {
  const rc = new THREE.Raycaster(new THREE.Vector3(...origin), new THREE.Vector3(...dir).normalize());
  const hit = rc.intersectObject(mesh, false)[0];
  return hit ? triFace[mesh.userData.tStart + hit.faceIndex] : -1;
};
const measure = async (body) => (await fetch(`${base}/api/model/${meta.id}/measure`,
  { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })).json();

const right = faceAt([200, 10, 10], [-1, 0, 0]);
const rightInfo = await measure({ type: 'face_info', face: right });
check('ray from +X hits the x=100 plane', meta.faces[right].type === 'plane' && rightInfo.rows.some(r => r.label === 'Normal' && r.value.startsWith('(1.0000')));
const top = faceAt([10, 10, 100], [0, 0, -1]);
const topInfo = await measure({ type: 'face_info', face: top });
check('ray from +Z hits the z=30 plane', topInfo.rows.some(r => r.label === 'Normal' && r.value.includes('0.0000, 1.0000)')));
const wallFace = faceAt([30, 5, 15], [0, 1, 0]);             // starts inside the material, first surface met is the D10 wall
const h = await measure({ type: 'hole', face: wallFace });
check('picked wall resolves to the D10 hole (exact diameter 10)', !!h.primary && Math.abs(h.primary[1] - 10) < 1e-9);
check('hole depth is exact (30)', !!h.hole && Math.abs(h.hole.length - 30) < 1e-9);
console.log(fails ? `\nFAILED ${fails}` : '\nALL PIPELINE CHECKS PASSED');
process.exit(fails ? 1 : 0);

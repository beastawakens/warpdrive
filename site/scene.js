// The two scroll scenes on the page: the lid closing (#leave) and opening again (#return).
// three.js is a trimmed copy of three 0.188.0, bundled with esbuild from only the names imported here.
import * as THREE from './three.js';

const $ = (s, el = document) => el.querySelector(s);
const root = document.documentElement;
const clamp = (v, a = 0, b = 1) => Math.min(b, Math.max(a, v));
const seg = (p, a, b) => clamp((p - a) / (b - a));
const ease = t => t * t * (3 - 2 * t);
const smooth = (p, a, b) => ease(seg(p, a, b));
const mix = (a, b, t) => a + (b - a) * t;
const OPEN = 112;

const canvas = $('#space');
const renderer = new THREE.WebGLRenderer({ canvas, alpha: true, antialias: true });
renderer.toneMapping = THREE.ACESFilmicToneMapping;
renderer.shadowMap.enabled = true;
renderer.shadowMap.type = THREE.VSMShadowMap;
renderer.shadowMap.autoUpdate = false;
const scene = new THREE.Scene();
const pmrem = new THREE.PMREMGenerator(renderer);
scene.environment = pmrem.fromScene(new THREE.RoomEnvironment(), 0.03).texture;
const camera = new THREE.PerspectiveCamera(30, 1, 0.5, 200);

/* what the screens say */
const INK = { fg: '#e9edf8', dim: '#8d96b4', red: '#ff8a6b', blue: '#8db8ff', green: '#7fdcaa', gold: '#f0cf8a' };
const TALK = [
  ['gold', '> The lid sensor test fails on wake. Find out why.'],
  ['', ''],
  ['', '  The handler reads the angle before the sensor is ready.'],
  ['', '  I will wait for the first reading, then compare.'],
  ['', ''],
  ['dim', '  Edited src/lid.ts'],
  ['green', '  + await sensor.ready()'],
  ['red', '  - const angle = sensor.read()'],
  ['green', '  + const angle = await sensor.next()'],
  ['', ''],
  ['dim', '  Running npm test']
];
const MORE = [['gold', '> warpdrive moved this session. Carry on.'], ['', ''], ['', '  Picking up where I left off: npm test'], ['green', '  42 tests passed']];
const TREE = [
  ['gold', '$ git status'], ['', 'On branch feature/lid-sensor'], ['', ''],
  ['dim', 'Staged'], ['green', '  modified:  src/lid.ts'], ['green', '  new file:  test/wake.test.ts'], ['', ''],
  ['dim', 'Not staged'], ['red', '  modified:  src/hinge.ts'], ['', ''],
  ['dim', 'Untracked'], ['red', '  notes/angles.md']
];
const ENV = [
  ['dim', '# .env, ignored by git'], ['', ''], ['', 'DATABASE_URL=••••••••••••'], ['', 'SENSOR_KEY=••••••••'], ['', 'PORT=4000'], ['', ''],
  ['dim', '# not copied: rebuilt over there'], ['dim', 'node_modules/'], ['dim', 'dist/'], ['dim', '.venv/']
];

function panel(title, lines, radius = 44) {
  const w = 1600, h = 1000, c = document.createElement('canvas');
  c.width = w; c.height = h;
  const x = c.getContext('2d'), tex = new THREE.CanvasTexture(c);
  tex.colorSpace = THREE.SRGBColorSpace; tex.anisotropy = renderer.capabilities.getMaxAnisotropy();
  const paint = (rows, caret) => {
    x.save(); x.clearRect(0, 0, w, h);
    x.beginPath(); x.roundRect(0, 0, w, h, radius); x.clip();
    const g = x.createLinearGradient(0, 0, w, h);
    g.addColorStop(0, '#141a3c'); g.addColorStop(1, '#090c22');
    x.fillStyle = g; x.fillRect(0, 0, w, h);
    x.fillStyle = 'rgba(255,255,255,.07)'; x.fillRect(0, 0, w, 84);
    x.font = '600 34px Archivo, system-ui, sans-serif'; x.fillStyle = INK.dim; x.textBaseline = 'middle';
    x.fillText(title, 56, 44);
    x.font = '500 41px ui-monospace, "SF Mono", Menlo, monospace';
    let y = 150;
    rows.forEach(([k, t]) => { x.fillStyle = INK[k] || INK.fg; x.fillText(t, 56, y); y += 66; });
    if (caret) { x.fillStyle = INK.blue; x.fillRect(56 + x.measureText(rows[rows.length - 1][1]).width + 14, y - 66 - 23, 22, 46); }
    x.restore(); tex.needsUpdate = true;
  };
  paint(lines, false);
  return { tex, paint };
}
const macScreen = panel('Claude Code in ~/src/lid-sensor', TALK, 26);
const talk = panel('Claude Code in ~/src/lid-sensor', TALK);
const tree = panel('Working tree', TREE);
const env = panel('Ignored files', ENV);

/* the laptop */
const alu = new THREE.MeshStandardMaterial({ color: 0xc9ced8, metalness: 1, roughness: .34 });
const black = new THREE.MeshStandardMaterial({ color: 0x07080c, metalness: .2, roughness: .5 });
const keyMat = new THREE.MeshStandardMaterial({ color: 0x15171d, metalness: .1, roughness: .62 });
const W = 3.2, D = 2.2;
const mac = new THREE.Group(), lid = new THREE.Group();
const box = (w, h, d, r, m) => { const o = new THREE.Mesh(new THREE.RoundedBoxGeometry(w, h, d, 5, r), m); o.castShadow = o.receiveShadow = true; return o; };
mac.add(box(W, .11, D, .05, alu));
const well = box(W * .86, .012, D * .47, .006, black); well.position.set(0, .053, -.32); mac.add(well);
const pad = box(W * .4, .008, D * .33, .004, new THREE.MeshStandardMaterial({ color: 0xb4bac6, metalness: 1, roughness: .42 }));
pad.position.set(0, .055, .68); mac.add(pad);
{ // keys: 6 rows, the last with a space bar
  const rows = [14, 14, 14, 13, 12, 9], kw = W * .84, kd = D * .45, m4 = new THREE.Matrix4(), list = [];
  rows.forEach((n, r) => {
    const rh = kd / 6, z = -.32 - kd / 2 + rh * (r + .5);
    const widths = r === 5 ? [1, 1, 1, 1.25, 5.4, 1.25, 1, 1, 1] : Array.from({ length: n }, (_, i) => (r > 0 && (i === 0 || i === n - 1)) ? 1.35 + r * .16 : 1);
    const unit = kw / widths.reduce((a, b) => a + b); let x = -kw / 2;
    widths.forEach(w => { list.push([x + w * unit / 2, z, w * unit - .028, rh - .028]); x += w * unit; });
  });
  const keys = new THREE.InstancedMesh(new THREE.RoundedBoxGeometry(1, 1, 1, 2, .08), keyMat, list.length);
  list.forEach(([x, z, w, d], i) => { m4.makeScale(w, .022, d); m4.setPosition(x, .066, z); keys.setMatrixAt(i, m4); });
  mac.add(keys);
}
lid.position.set(0, .06, -D / 2 + .02);
const shell = box(W, .055, D - .02, .026, alu); shell.position.set(0, .03, D / 2 - .01); lid.add(shell);
const flat = (w, h, mat, y, z, up) => { const o = new THREE.Mesh(new THREE.PlaneGeometry(w, h), mat); o.rotation.x = up ? -Math.PI / 2 : Math.PI / 2; o.position.set(0, y, z); return o; };
lid.add(flat(W - .05, D - .07, new THREE.MeshBasicMaterial({ color: 0x05060b }), -.002, D / 2 - .01));
const glass = new THREE.MeshBasicMaterial({ map: macScreen.tex, transparent: true, toneMapped: false });
lid.add(flat(W - .17, (W - .17) * .625, glass, -.006, D / 2 + .02));
{ // the streaming-stars mark on the outside of the lid
  const c = document.createElement('canvas'); c.width = c.height = 256; const x = c.getContext('2d');
  x.scale(16, 16); x.translate(8, 8); x.rotate(-28 * Math.PI / 180); x.translate(-8, -8); x.fillStyle = '#fff';
  ['M4 4L12.5 2.5A1.5 1.5 0 0 1 12.5 5.5Z', 'M1 8.5L13.8 6.7A1.8 1.8 0 0 1 13.8 10.3Z', 'M5.5 13L11 11.6A1.4 1.4 0 0 1 11 14.4Z'].forEach(d => x.fill(new Path2D(d)));
  const mark = flat(.46, .46, new THREE.MeshStandardMaterial({ map: new THREE.CanvasTexture(c), transparent: true, color: 0x39415a, metalness: 1, roughness: .15 }), .0585, D / 2, true);
  mark.rotation.z = Math.PI; lid.add(mark);
}
mac.add(lid); scene.add(mac);
const screenLight = new THREE.PointLight(0x8fa6ff, 0, 5, 1.6); screenLight.position.set(0, .8, -.2); mac.add(screenLight);
const leakLight = new THREE.PointLight(0xff5a36, 0, 7, 1.4); leakLight.position.set(0, .05, 1.5); mac.add(leakLight);

/* the other machine: a small gold box, after the DGX Spark */
const spark = new THREE.Group();
{
  const gold = new THREE.MeshStandardMaterial({ color: 0xcfa257, metalness: 1, roughness: .3 });
  const c = document.createElement('canvas'); c.width = 1024; c.height = 340; const x = c.getContext('2d');
  x.fillStyle = '#c39a52'; x.fillRect(0, 0, 1024, 340);
  let s = 7; const rnd = () => (s = (s * 16807) % 2147483647) / 2147483647; // the same foam each time
  for (let i = 0; i < 5200; i++) {
    const r = 3 + rnd() * 10, a = rnd() * 1024, b = rnd() * 340;
    x.fillStyle = 'rgba(20,12,2,' + (.12 + rnd() * .34) + ')'; x.beginPath(); x.arc(a, b, r, 0, 7); x.fill();
    x.strokeStyle = 'rgba(255,226,160,' + (.15 + rnd() * .5) + ')'; x.lineWidth = 1.6; x.beginPath(); x.arc(a, b, r, 3.4, 5.6); x.stroke();
  }
  const foamTex = new THREE.CanvasTexture(c); foamTex.colorSpace = THREE.SRGBColorSpace;
  const foam = new THREE.MeshStandardMaterial({ map: foamTex, bumpMap: new THREE.CanvasTexture(c), bumpScale: 3, metalness: .85, roughness: .42 });
  spark.add(box(1.7, .58, 1.7, .05, gold));
  const face = new THREE.Mesh(new THREE.PlaneGeometry(1.6, .5), foam); face.position.z = .8505; spark.add(face);
}
scene.add(spark);

/* the cargo */
const slabs = [talk, tree, env].map(p => {
  const o = new THREE.Mesh(new THREE.PlaneGeometry(2.72, 1.7), new THREE.MeshBasicMaterial({ map: p.tex, transparent: true, side: THREE.DoubleSide, toneMapped: false, depthWrite: false }));
  scene.add(o); return o;
});

/* light */
const sun = new THREE.DirectionalLight(0xfff4e2, 3.2);
sun.position.set(-3.5, 6.5, 4); sun.castShadow = true; sun.shadow.mapSize.set(2048, 2048); sun.shadow.radius = 14; sun.shadow.blurSamples = 20; sun.shadow.bias = -.0004;
Object.assign(sun.shadow.camera, { left: -8, right: 8, top: 8, bottom: -8, near: 1, far: 22 });
scene.add(sun);
const rim = new THREE.DirectionalLight(0x6d8cff, 0); rim.position.set(3, 2.5, -5); scene.add(rim);
const floor = new THREE.Mesh(new THREE.PlaneGeometry(11, 8), new THREE.ShadowMaterial({ opacity: .28, color: 0x0a1030 }));
floor.rotation.x = -Math.PI / 2; floor.receiveShadow = true; scene.add(floor);

/* starlight: each star is a quad stretched from where it is to where it was */
const DEEP = 90, COUNT = innerWidth < 700 ? 900 : 2200;
const starGeo = new THREE.InstancedBufferGeometry();
starGeo.setAttribute('position', new THREE.BufferAttribute(new Float32Array([0, -1, 0, 1, -1, 0, 1, 1, 0, 0, 1, 0]), 3));
starGeo.setIndex([0, 1, 2, 0, 2, 3]);
{
  const s = new Float32Array(COUNT * 4);
  for (let i = 0; i < COUNT; i++) s.set([Math.random() * 6.2832, 1.1 + Math.pow(Math.random(), .7) * 17, Math.random(), Math.random()], i * 4);
  starGeo.setAttribute('seed', new THREE.InstancedBufferAttribute(s, 4));
}
const starMat = new THREE.ShaderMaterial({
  transparent: true, depthWrite: false, side: THREE.DoubleSide, blending: THREE.AdditiveBlending,
  uniforms: { uT: { value: 0 }, uLen: { value: .1 }, uTint: { value: new THREE.Color(0xff5a36) }, uShift: { value: 0 }, uAlpha: { value: 0 }, uRes: { value: new THREE.Vector2(1, 1) }, uPx: { value: 1 } },
  vertexShader: [
    'attribute vec4 seed; uniform float uT, uLen, uPx; uniform vec2 uRes; varying float vA; varying float vU; varying float vK;',
    'void main(){',
    '  float z = fract(seed.z + uT) * ' + DEEP + '.0 - ' + (DEEP - 7) + '.0;',
    '  vec3 a = vec3(cos(seed.x) * seed.y, sin(seed.x) * seed.y, z), b = a; b.z -= uLen * (.4 + seed.w);',
    '  a.z = min(a.z, 7.4);',
    '  mat4 m = projectionMatrix * viewMatrix; vec4 A = m * vec4(a, 1.), B = m * vec4(b, 1.);',
    '  A.w = max(A.w, .05); B.w = max(B.w, .05);',
    '  vec2 sa = A.xy / A.w * uRes, sb = B.xy / B.w * uRes, d = sa - sb; float l = max(length(d), .001);',
    '  vec2 n = d / l, s = vec2(-n.y, n.x);',
    '  float px = clamp(16. / B.w * (.5 + seed.w), .7, 3.2) * uPx;',
    '  vec2 o = mix(sb - n * px, sa + n * px, position.x) + s * position.y * px;',
    '  vU = position.x; vK = seed.w; vA = smoothstep(-' + (DEEP - 8) + '.0, -30., z) * smoothstep(7.4, 3., z);',
    '  gl_Position = vec4(o / uRes, 0., 1.);',
    '}'].join('\n'),
  fragmentShader: [
    'uniform vec3 uTint; uniform float uShift, uAlpha; varying float vA, vU, vK;',
    'void main(){ vec3 c = mix(vec3(.86, .9, 1.), mix(uTint, vec3(1.), vU * vU * .75), uShift * step(vK, .82));',
    '  gl_FragColor = vec4(c, vA * uAlpha * mix(.12, 1., vU)); }'].join('\n')
});
const stars = new THREE.Mesh(starGeo, starMat); stars.frustumCulled = false; stars.renderOrder = -1; scene.add(stars);

/* a soft glow, for the seam under the lid and the jump */
const glowMat = new THREE.ShaderMaterial({
  transparent: true, depthWrite: false, depthTest: false, blending: THREE.AdditiveBlending,
  uniforms: { uC: { value: new THREE.Color(0xff5a36) }, uA: { value: 0 } },
  vertexShader: 'varying vec2 v; void main(){ v = uv * 2. - 1.; gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.); }',
  fragmentShader: 'uniform vec3 uC; uniform float uA; varying vec2 v; void main(){ float d = length(v); float g = pow(max(0., 1. - d), 2.4); gl_FragColor = vec4(mix(uC, vec3(1.), smoothstep(.5, 1.05, g * uA)), g * uA); }'
});
const glow = new THREE.Mesh(new THREE.PlaneGeometry(1, 1), glowMat); glow.renderOrder = 5; scene.add(glow);

const AWAY = new THREE.Color(0xff4a24), HOME = new THREE.Color(0x3f7dff), V = new THREE.Vector3();
let wide = true, aspect = 1, pull = 1, high = 1, gaps = null;
const VIEW = 2 * Math.tan(15 * Math.PI / 180); // height the camera sees, per unit of distance
function size() {
  const w = innerWidth, h = canvas.clientHeight || innerHeight, dpr = Math.min(devicePixelRatio || 1, 2);
  renderer.setPixelRatio(dpr); renderer.setSize(w, h, false);
  aspect = w / h; wide = aspect > 1.05; pull = wide ? Math.pow(Math.max(1, 1.6 / aspect), 1.6) : Math.max(1, 1.02 / aspect);
  high = h; gaps = null;
  if (!wide) { // on a narrow window the picture stands in the gap above the text
    const gap = (box, above, below, tall, across) => {
      const top = box.getBoundingClientRect().top, a = above ? above.getBoundingClientRect().bottom - top : 70;
      const b = Math.min(...below.map(e => e.getBoundingClientRect().top - top)) - 10;
      return { a, b, d: Math.max(across / (aspect * VIEW), tall * h / (Math.max(b - a, 60) * VIEW)) };
    };
    const [leaving, coming] = document.querySelectorAll('.pin');
    gaps = {
      hero: gap($('.hero'), $('.hero h1'), [$('.lede')], 2.85, 4),
      lid: gap(leaving, $('.degrees'), [$('.lidcap h2')], 2.6, 4),
      cargo: gap(leaving, null, [...leaving.querySelectorAll('.cap:not(.lidcap) h2')], 2.95, 3.4),
      home: gap(coming, null, [$('.homecap h2')], 2.85, 4),
    };
  }
  camera.aspect = aspect; camera.updateProjectionMatrix();
  starMat.uniforms.uRes.value.set(w * dpr, h * dpr); starMat.uniforms.uPx.value = dpr;
}

/* poses */
function standAt(px) { // the height that puts the laptop's front corner on this line of the window
  camera.updateMatrixWorld();
  const a = V.set(0, -.5, 1.5).project(camera).y, b = V.set(0, -1.5, 1.5).project(camera).y;
  return -.5 - (1 - 2 * px / high - a) / (b - a) + .07;
}
function setLid(deg) { lid.rotation.x = -deg * Math.PI / 180; }
let clock = 0, starT = 0;
function room(day, warm) { // daylight in the room, 1 to 0
  const sky = smooth(day, .28, .84); // quick through the middle, where neither text colour reads well
  root.style.setProperty('--day', sky.toFixed(3));
  root.style.setProperty('--fg', sky > .56 ? 'var(--ink)' : 'var(--star)'); // a blend of the two would vanish at dusk
  scene.environmentIntensity = mix(.1, .95, day);
  sun.intensity = 3.4 * day; rim.intensity = mix(2.2, 0, day);
  floor.material.opacity = .3 * day; floor.visible = day > .02;
  sun.color.set(warm ? 0xffe3c2 : 0xfff4e2);
}
function hideCargo() { slabs.forEach(s => { s.visible = false; }); spark.visible = false; }

function leave(p, dt) {
  const deg = OPEN * (1 - smooth(p, .05, .27)), day = 1 - smooth(p, .08, .25);
  room(day, false);
  const dive = smooth(p, .27, .345), seam = smooth(p, .174, .26), jump = smooth(p, .3, .38), land = smooth(p, .71, .8);
  const inside = p > .332;
  mac.visible = !inside; hideCargo();
  if (!inside) {
    const side = wide ? 1.3 : 0, c = smooth(p, .1, .3), up = smooth(p, .05, .11);
    const far = wide ? mix(8.6, 7.4, c) * pull : mix(gaps.hero.d, mix(gaps.lid.d, 7.4 * pull, smooth(p, .17, .28)), up);
    camera.position.set(0, mix(mix(1.75, 1.0, c), -.28, dive), mix(far, 2.6, dive));
    camera.lookAt(0, mix(mix(0, -.3, c), -.28, dive), 0);
    mac.position.set(mix(side, 0, c), wide ? mix(-1.2, -.35, c) : mix(standAt(mix(gaps.hero.b, gaps.lid.b, up)), -.35, dive), 0);
    mac.rotation.y = mix(wide ? -.42 : -.3, 0, c); floor.position.y = mac.position.y - .056; setLid(deg);
    rim.intensity *= 1 - dive; scene.environmentIntensity *= 1 - dive * .9;
    screenLight.intensity = 2.4 * (1 - day * .75) * seg(deg, 4, 50); leakLight.intensity = 6 * seam * (1 - dive);
    glow.position.set(mac.position.x, mac.position.y + .07, 1.16); glow.scale.set(mix(4.6, 9, dive), mix(.34 + seam * .3, 9, dive), 1);
    glowMat.uniforms.uA.value = seam * mix(.75, 1, dive);
  } else {
    const g = !wide && gaps.cargo, z = g ? g.d : 8.2 * pull, y = g ? .64 - (.5 - (g.a + g.b) / 2 / high) * VIEW * z : 0;
    camera.position.set(0, y, z); camera.lookAt(0, y, 0);
    glow.position.set(0, 0, -6); const f = 1 - smooth(p, .332, .415);
    glow.scale.setScalar(mix(9, 46, f)); glowMat.uniforms.uA.value = Math.max(f, .34 * (1 - land));
    // cargo: the caption on show picks the slab in front
    const at = smooth(p, .47, .5) + smooth(p, .585, .615), inn = smooth(p, .34, .415);
    const ox = wide ? 1.55 : 0, oy = wide ? 0 : .85, fit = wide ? 1 : .9;
    slabs.forEach((s, i) => {
      const d = i - at, k = Math.abs(d), into = i ? smooth(p, .715 + i * .012, .78) : 0;
      s.visible = true;
      s.position.set(ox + d * .5, oy - d * 1.02 + Math.sin(clock * .7 + i * 2) * .035 * (1 - land), -k * 2.3 - (1 - inn) * 40);
      s.rotation.set(d * .1, (wide ? -.3 : -.12) + Math.sin(clock * .5 + i) * .025 * (1 - land), d * -.02);
      let sc = fit, al = clamp(1 - k * .55) * inn;
      if (i) { s.position.lerp(V.set(ox, oy - 1.35, 0), into); sc *= 1 - into; al *= 1 - into; }
      else { s.position.lerp(V.set(ox, oy + .42, 0), land); s.rotation.y = mix(s.rotation.y, wide ? -.24 : -.08, land); al = mix(al, 1, land); sc = mix(sc, fit * .98, land); }
      s.scale.setScalar(Math.max(sc, .001)); s.material.opacity = al;
    });
    const come = 1 - Math.pow(1 - seg(p, .67, .8), 3);
    spark.visible = p > .67; spark.position.set(ox, mix(oy - .4, oy - 1.12, come), mix(-70, 0, come)); spark.scale.setScalar(fit);
    spark.rotation.set(.1, -.62 + seg(p, .8, 1) * .25, 0);
    scene.environmentIntensity = mix(.1, .8, land); rim.intensity = 2.5;
    talkRows(p > .815 ? Math.floor(seg(p, .815, .92) * 4.99) : 0);
  }
  const run = jump * (1 - land);
  starT += dt * (.004 + run * .62); starMat.uniforms.uT.value = starT % 1;
  starMat.uniforms.uLen.value = .12 + run * 15; starMat.uniforms.uShift.value = run; starMat.uniforms.uTint.value.copy(AWAY);
  starMat.uniforms.uAlpha.value = (1 - day) * mix(.55, .95, run); glowMat.uniforms.uC.value.copy(AWAY); leakLight.color.copy(AWAY);
  return deg;
}
let shown = -1;
function talkRows(n) { // the same conversation, a few lines later
  if (n === shown) return; shown = n;
  talk.paint(n ? TALK.slice(n + 1).concat(MORE.slice(0, n)) : TALK, true);
}
function comeBack(p, dt) {
  const deg = OPEN * smooth(p, .42, .8), day = smooth(p, .5, .84), run = 1 - smooth(p, .2, .44);
  room(day, true); hideCargo();
  mac.visible = true; const side = wide ? 1.35 : 0;
  camera.position.set(0, 1.6, wide ? 8.6 * pull : gaps.home.d); camera.lookAt(0, 0, 0);
  mac.position.set(side, wide ? -.95 : standAt(gaps.home.b), mix(-26, 0, 1 - Math.pow(1 - seg(p, .06, .42), 3)));
  mac.rotation.y = mix(.5, -.4, smooth(p, .1, .85)); floor.position.y = mac.position.y - .056; setLid(deg);
  screenLight.intensity = 2.6 * seg(deg, 4, 50) * (1 - day * .7);
  const seam = smooth(p, .3, .43) * (1 - smooth(p, .5, .72)); leakLight.intensity = 14 * seam;
  glow.position.set(side, mac.position.y + .1, mac.position.z + 1.1); glow.scale.set(5, .7, 1); glowMat.uniforms.uA.value = seam;
  slabs[0].visible = p < .42; // the conversation flies back in under the lid
  const t = smooth(p, .12, .42);
  slabs[0].position.set(mix(wide ? 2.1 : .4, side, t), mix(.75, mac.position.y + .1, t), mix(2.4, mac.position.z + 1.4, t));
  slabs[0].rotation.set(-t * 1.5, -.35 * (1 - t), 0);
  slabs[0].scale.setScalar(mix(1, .6, t)); slabs[0].material.opacity = smooth(p, .02, .1) * (1 - smooth(p, .32, .39));
  starT -= dt * (.004 + run * .5); starMat.uniforms.uT.value = ((starT % 1) + 1) % 1;
  starMat.uniforms.uLen.value = .12 + run * 13; starMat.uniforms.uShift.value = Math.max(run, .15); starMat.uniforms.uTint.value.copy(HOME);
  starMat.uniforms.uAlpha.value = (1 - day) * mix(.55, .9, run); glowMat.uniforms.uC.value.copy(HOME); leakLight.color.copy(HOME);
  return deg;
}

/* scroll drives everything, and a little easing takes out the wheel's steps */
const stages = [{ el: $('#leave'), pose: leave, at: 0 }, { el: $('#return'), pose: comeBack, at: 0 }];
stages.forEach(s => { s.caps = [...s.el.querySelectorAll('[data-in]')].map(el => ({ el, a: +el.dataset.in, b: +el.dataset.out })); });
const progress = r => clamp(-r.top / Math.max(1, r.height - innerHeight));
const angleNum = $('#angle'), title = $('#shut');
let last = 0, screenState = '', raf = 0, nap = 0, posed = '';
function paintStage(s, dt) {
  const deg = s.pose(s.at, dt), first = s === stages[0];
  if (first) {
    angleNum.textContent = Math.round(deg);
    angleNum.parentNode.classList.toggle('gone', deg <= 45);
    title.style.transform = 'perspective(900px) rotateX(' + (-86 * smooth(s.at, .012, .085)).toFixed(2) + 'deg)'; // the words shut first
  }
  for (const c of s.caps) {
    const o = Math.min(c.a <= 0 ? 1 : seg(s.at, c.a, c.a + .025), c.b >= 1 ? 1 : 1 - seg(s.at, c.b - .02, c.b));
    c.el.style.opacity = o.toFixed(3); c.el.style.pointerEvents = o < .5 ? 'none' : ''; // still there for screen readers
  }
  const pose = first + s.at.toFixed(4); if (pose !== posed) { posed = pose; renderer.shadowMap.needsUpdate = true; }
  const caret = Math.floor(performance.now() / 600) % 2 === 0, state = first + '' + caret;
  if (state !== screenState && mac.visible) { screenState = state; macScreen.paint(first ? TALK : TALK.slice(5).concat(MORE), caret); }
  renderer.render(scene, camera);
}
function frame(now) {
  const dt = Math.min(.05, (now - last) / 1000); last = now; clock += dt; raf = 0;
  let live = null, busy = false;
  for (const s of stages) {
    const r = s.el.getBoundingClientRect(), target = progress(r), on = r.bottom > 0 && r.top < innerHeight;
    s.at = on && Math.abs(target - s.at) < .5 ? s.at + (target - s.at) * (1 - Math.exp(-dt * 9)) : target;
    if (Math.abs(target - s.at) < .0002) s.at = target; else busy = true;
    if (on) { live = s; canvas.style.transform = 'translateY(' + Math.min(0, r.bottom - innerHeight) + 'px)'; } // leave with the stage
  }
  canvas.style.visibility = live ? 'visible' : 'hidden';
  if (!live) return; // a scroll wakes it
  paintStage(live, dt);
  const flying = live === stages[0] ? live.at > .3 && live.at < .8 : live.at < .44;
  if (busy || flying) wake(); else nap = setTimeout(wake, 600 - performance.now() % 600); // only the caret blinks
}
function wake() { clearTimeout(nap); if (!raf && root.classList.contains('go')) raf = requestAnimationFrame(frame); }

// The page grows when the scenes start. Keep the reader where they were.
function keepPlace(change) {
  const el = scrollY > 0 && [...document.querySelectorAll('main > section')].findLast(s => s.getBoundingClientRect().top <= 130);
  const was = el && el.getBoundingClientRect().top;
  change();
  if (el && !stages.some(s => s.el === el)) scrollBy({ top: el.getBoundingClientRect().top - was, behavior: 'instant' });
}
const calm = matchMedia('(prefers-reduced-motion: reduce)'), tall = matchMedia('(min-height: 600px)');
function apply() { // scenes on a tall enough window, one still picture for reduced motion, plain sections otherwise
  keepPlace(() => {
    root.classList.toggle('go', tall.matches && !calm.matches);
    root.classList.toggle('still', tall.matches && calm.matches);
  });
  canvas.style.transform = canvas.style.visibility = '';
  if (!root.classList.contains('go')) {
    stages.forEach(s => s.caps.forEach(c => { c.el.style.opacity = c.el.style.pointerEvents = ''; })); title.style.transform = '';
  }
  resize();
  if (!root.classList.contains('go')) { root.style.removeProperty('--day'); root.style.removeProperty('--fg'); }
}
function resize() {
  size(); posed = '';
  if (root.classList.contains('still')) { leave(0, 0); renderer.shadowMap.needsUpdate = true; renderer.render(scene, camera); }
  wake();
}
async function start() {
  await Promise.race([document.fonts.load('600 34px Archivo'), new Promise(r => setTimeout(r, 1500))]).catch(() => {});
  [macScreen, talk].forEach(p => p.paint(TALK, false)); tree.paint(TREE); env.paint(ENV);
  apply();
  calm.addEventListener('change', apply); tall.addEventListener('change', apply);
  addEventListener('resize', resize); addEventListener('scroll', wake, { passive: true });
  $('.hero').addEventListener('focusin', () => { if (root.classList.contains('go')) scrollTo(0, 0); }); // its links fade out with it
}
start();

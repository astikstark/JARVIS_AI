/**
 * Jarvis 4K WebGL2 3D Holographic Engine
 * Renders a volumetric plasma Arc Reactor core, counter-rotating 3D Stark
 * gyroscopic rings, geodesic containment cage, 3,200-particle spherical nebula,
 * audio-reactive 3D spectrum halo, and perspective sonar horizon grid.
 */

(function (global) {
  "use strict";

  // Minimal high-speed column-major 4x4 matrix math
  const Mat4 = {
    create() {
      const m = new Float32Array(16);
      m[0] = m[5] = m[10] = m[15] = 1;
      return m;
    },
    perspective(out, fovy, aspect, near, far) {
      const f = 1.0 / Math.tan(fovy / 2);
      out.fill(0);
      out[0] = f / aspect;
      out[5] = f;
      out[10] = (far + near) / (near - far);
      out[11] = -1;
      out[14] = (2 * far * near) / (near - far);
      return out;
    },
    lookAt(out, eye, center, up) {
      let x0, x1, x2, y0, y1, y2, z0, z1, z2, len;
      z0 = eye[0] - center[0];
      z1 = eye[1] - center[1];
      z2 = eye[2] - center[2];
      len = Math.hypot(z0, z1, z2) || 1;
      z0 /= len; z1 /= len; z2 /= len;
      x0 = up[1] * z2 - up[2] * z1;
      x1 = up[2] * z0 - up[0] * z2;
      x2 = up[0] * z1 - up[1] * z0;
      len = Math.hypot(x0, x1, x2) || 1;
      x0 /= len; x1 /= len; x2 /= len;
      y0 = z1 * x2 - z2 * x1;
      y1 = z2 * x0 - z0 * x2;
      y2 = z0 * x1 - z1 * x0;
      out[0] = x0; out[1] = y0; out[2] = z0; out[3] = 0;
      out[4] = x1; out[5] = y1; out[6] = z1; out[7] = 0;
      out[8] = x2; out[9] = y2; out[10] = z2; out[11] = 0;
      out[12] = -(x0 * eye[0] + x1 * eye[1] + x2 * eye[2]);
      out[13] = -(y0 * eye[0] + y1 * eye[1] + y2 * eye[2]);
      out[14] = -(z0 * eye[0] + z1 * eye[1] + z2 * eye[2]);
      out[15] = 1;
      return out;
    },
    fromEulerScale(rx, ry, rz, sx, sy, sz) {
      const cx = Math.cos(rx), sxr = Math.sin(rx);
      const cy = Math.cos(ry), syr = Math.sin(ry);
      const cz = Math.cos(rz), szr = Math.sin(rz);
      const out = new Float32Array(16);
      // Z * Y * X rotation with uniform/axis scale
      out[0] = cy * cz * sx;
      out[1] = (sxr * syr * cz + cx * szr) * sx;
      out[2] = (-cx * syr * cz + sxr * szr) * sx;
      out[3] = 0;
      out[4] = -cy * szr * sy;
      out[5] = (-sxr * syr * szr + cx * cz) * sy;
      out[6] = (cx * syr * szr + sxr * cz) * sy;
      out[7] = 0;
      out[8] = syr * sz;
      out[9] = -sxr * cy * sz;
      out[10] = cx * cy * sz;
      out[11] = 0;
      out[12] = 0; out[13] = 0; out[14] = 0; out[15] = 1;
      return out;
    },
  };

  function compileShader(gl, type, src) {
    const sh = gl.createShader(type);
    gl.shaderSource(sh, src);
    gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
      console.error("Shader error:", gl.getShaderInfoLog(sh));
      gl.deleteShader(sh);
      return null;
    }
    return sh;
  }

  function createProgram(gl, vsSrc, fsSrc) {
    const vs = compileShader(gl, gl.VERTEX_SHADER, vsSrc);
    const fs = compileShader(gl, gl.FRAGMENT_SHADER, fsSrc);
    if (!vs || !fs) return null;
    const prog = gl.createProgram();
    gl.attachShader(prog, vs);
    gl.attachShader(prog, fs);
    gl.linkProgram(prog);
    if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) {
      console.error("Program link error:", gl.getProgramInfoLog(prog));
      return null;
    }
    return prog;
  }

  // --- GLSL Shaders ---

  const CORE_VS = `#version 300 es
    precision highp float;
    layout(location = 0) in vec3 aPos;
    layout(location = 1) in vec3 aNormal;
    uniform mat4 uProj;
    uniform mat4 uView;
    uniform mat4 uModel;
    uniform float uTime;
    uniform float uAudio;
    uniform float uLoad;
    out vec3 vNormal;
    out vec3 vWorldPos;
    out vec3 vLocalPos;
    out float vPulse;

    float waveField(vec3 p, float t) {
      float w1 = sin(p.x * 5.0 + t * 2.4) * cos(p.y * 5.0 - t * 1.9);
      float w2 = sin(p.z * 6.5 - t * 3.1) * cos(p.x * 4.0 + p.y * 4.0);
      return (w1 + 0.65 * w2) * 0.5;
    }

    void main() {
      float wave = waveField(aPos, uTime);
      float amp = 0.045 + uAudio * 0.16 + uLoad * 0.05;
      vec3 displaced = aPos + aNormal * (wave * amp);
      vec4 world = uModel * vec4(displaced, 1.0);
      vWorldPos = world.xyz;
      vLocalPos = aPos;
      vNormal = normalize(mat3(uModel) * aNormal);
      vPulse = wave;
      gl_Position = uProj * uView * world;
    }
  `;

  const CORE_FS = `#version 300 es
    precision highp float;
    in vec3 vNormal;
    in vec3 vWorldPos;
    in vec3 vLocalPos;
    in float vPulse;
    uniform vec3 uCamPos;
    uniform vec3 uPrimaryColor;
    uniform vec3 uSecondaryColor;
    uniform float uTime;
    uniform float uAudio;
    out vec4 fragColor;

    void main() {
      vec3 N = normalize(vNormal);
      vec3 V = normalize(uCamPos - vWorldPos);
      float ndotv = abs(dot(N, V));
      float fresnel = pow(1.0 - ndotv, 2.6);

      // Intricate Stark Arc Reactor plasma filaments & latitude energy ribs
      float rings = pow(0.5 + 0.5 * sin(vLocalPos.y * 28.0 - uTime * 4.2), 3.0);
      float meridians = pow(0.5 + 0.5 * sin(atan(vLocalPos.z, vLocalPos.x) * 10.0 + uTime * 2.0), 3.0);
      float lattice = smoothstep(0.55, 0.98, max(rings, meridians));
      float coreGlow = 0.08 + fresnel * 0.72 + lattice * 0.34 + max(0.0, vPulse) * 0.16 + uAudio * 0.32;

      vec3 col = mix(uSecondaryColor * 0.7, uPrimaryColor, clamp(fresnel * 0.8 + lattice * 0.45, 0.0, 1.0));
      col += vec3(0.55, 0.95, 1.0) * pow(fresnel, 4.5) * (0.55 + uAudio * 0.6);
      float alpha = clamp(0.04 + fresnel * 0.62 + lattice * 0.22 + uAudio * 0.14, 0.04, 0.78);
      fragColor = vec4(col * coreGlow, alpha);
    }
  `;

  const LINE_VS = `#version 300 es
    precision highp float;
    layout(location = 0) in vec3 aPos;
    layout(location = 1) in float aIntensity;
    uniform mat4 uProj;
    uniform mat4 uView;
    uniform mat4 uModel;
    out float vIntensity;
    out vec3 vWorld;
    void main() {
      vec4 w = uModel * vec4(aPos, 1.0);
      vWorld = w.xyz;
      vIntensity = aIntensity;
      gl_Position = uProj * uView * w;
    }
  `;

  const LINE_FS = `#version 300 es
    precision highp float;
    in float vIntensity;
    in vec3 vWorld;
    uniform vec3 uColor;
    uniform float uOpacity;
    uniform float uFogDist;
    out vec4 fragColor;
    void main() {
      float dist = length(vWorld.xz);
      float fade = uFogDist > 0.0 ? clamp(1.0 - dist / uFogDist, 0.0, 1.0) : 1.0;
      fragColor = vec4(uColor * (0.7 + 0.6 * vIntensity), uOpacity * vIntensity * fade);
    }
  `;

  const PARTICLE_VS = `#version 300 es
    precision highp float;
    layout(location = 0) in vec3 aPos;
    layout(location = 1) in float aSeed;
    uniform mat4 uProj;
    uniform mat4 uView;
    uniform mat4 uModel;
    uniform float uTime;
    uniform float uAudio;
    uniform float uDpr;
    out float vAlpha;
    out float vSeed;
    void main() {
      float radialPulse = 1.0 + sin(uTime * 2.2 + aSeed * 18.0) * (0.04 + uAudio * 0.14);
      vec3 p = aPos * radialPulse;
      vec4 viewPos = uView * uModel * vec4(p, 1.0);
      gl_Position = uProj * viewPos;
      float depth = max(0.6, -viewPos.z);
      gl_PointSize = clamp((16.0 + aSeed * 18.0 + uAudio * 14.0) * uDpr / depth, 1.5, 16.0);
      vAlpha = 0.35 + 0.55 * (0.5 + 0.5 * sin(uTime * 3.0 + aSeed * 25.0));
      vSeed = aSeed;
    }
  `;

  const PARTICLE_FS = `#version 300 es
    precision highp float;
    in float vAlpha;
    in float vSeed;
    uniform vec3 uPrimaryColor;
    uniform vec3 uSecondaryColor;
    out vec4 fragColor;
    void main() {
      vec2 uv = gl_PointCoord * 2.0 - 1.0;
      float r2 = dot(uv, uv);
      if (r2 > 1.0) discard;
      float glow = pow(1.0 - r2, 2.2);
      vec3 col = mix(uSecondaryColor, uPrimaryColor, fract(vSeed * 7.13));
      fragColor = vec4(col * 1.4, glow * vAlpha);
    }
  `;

  // --- Procedural Geometry Builders ---

  function buildIcosphere(radius, subdivisions) {
    const t = (1 + Math.sqrt(5)) / 2;
    let verts = [
      [-1, t, 0], [1, t, 0], [-1, -t, 0], [1, -t, 0],
      [0, -1, t], [0, 1, t], [0, -1, -t], [0, 1, -t],
      [t, 0, -1], [t, 0, 1], [-t, 0, -1], [-t, 0, 1],
    ].map((v) => {
      const l = Math.hypot(v[0], v[1], v[2]);
      return [v[0] / l, v[1] / l, v[2] / l];
    });
    let faces = [
      [0,11,5],[0,5,1],[0,1,7],[0,7,10],[0,10,11],
      [1,5,9],[5,11,4],[11,10,2],[10,7,6],[7,1,8],
      [3,9,4],[3,4,2],[3,2,6],[3,6,8],[3,8,9],
      [4,9,5],[2,4,11],[6,2,10],[8,6,7],[9,8,1],
    ];
    const cache = new Map();
    const midpoint = (i1, i2) => {
      const key = i1 < i2 ? `${i1}_${i2}` : `${i2}_${i1}`;
      if (cache.has(key)) return cache.get(key);
      const a = verts[i1], b = verts[i2];
      const m = [(a[0] + b[0]) * 0.5, (a[1] + b[1]) * 0.5, (a[2] + b[2]) * 0.5];
      const l = Math.hypot(m[0], m[1], m[2]);
      const idx = verts.length;
      verts.push([m[0] / l, m[1] / l, m[2] / l]);
      cache.set(key, idx);
      return idx;
    };
    for (let s = 0; s < subdivisions; s++) {
      const next = [];
      for (const [a, b, c] of faces) {
        const ab = midpoint(a, b), bc = midpoint(b, c), ca = midpoint(c, a);
        next.push([a, ab, ca], [b, bc, ab], [c, ca, bc], [ab, bc, ca]);
      }
      faces = next;
    }
    const pos = new Float32Array(faces.length * 9);
    const norm = new Float32Array(faces.length * 9);
    let ptr = 0;
    for (const [a, b, c] of faces) {
      for (const idx of [a, b, c]) {
        const v = verts[idx];
        norm[ptr] = v[0]; norm[ptr + 1] = v[1]; norm[ptr + 2] = v[2];
        pos[ptr] = v[0] * radius; pos[ptr + 1] = v[1] * radius; pos[ptr + 2] = v[2] * radius;
        ptr += 3;
      }
    }
    return { pos, norm, count: faces.length * 3 };
  }

  function buildWireframeCage(radius) {
    const iso = buildIcosphere(radius, 1);
    const lines = [];
    for (let i = 0; i < iso.pos.length; i += 9) {
      const p0 = [iso.pos[i], iso.pos[i + 1], iso.pos[i + 2]];
      const p1 = [iso.pos[i + 3], iso.pos[i + 4], iso.pos[i + 5]];
      const p2 = [iso.pos[i + 6], iso.pos[i + 7], iso.pos[i + 8]];
      lines.push(...p0, 0.9, ...p1, 0.9, ...p1, 0.9, ...p2, 0.9, ...p2, 0.9, ...p0, 0.9);
    }
    return new Float32Array(lines);
  }

  function buildSegmentedRing(radius, segments, arcRatio, tickEvery) {
    const verts = [];
    for (let i = 0; i < segments; i++) {
      const a0 = (i / segments) * Math.PI * 2;
      const a1 = ((i + arcRatio) / segments) * Math.PI * 2;
      const x0 = Math.cos(a0) * radius, z0 = Math.sin(a0) * radius;
      const x1 = Math.cos(a1) * radius, z1 = Math.sin(a1) * radius;
      const bright = i % 4 === 0 ? 1.0 : 0.65;
      verts.push(x0, 0, z0, bright, x1, 0, z1, bright);
      if (tickEvery > 0 && i % tickEvery === 0) {
        const rIn = radius * 0.92;
        const rOut = radius * 1.08;
        verts.push(Math.cos(a0) * rIn, 0, Math.sin(a0) * rIn, 1.0, Math.cos(a0) * rOut, 0, Math.sin(a0) * rOut, 1.0);
      }
    }
    return new Float32Array(verts);
  }

  function buildHorizonGrid(halfSize, step) {
    const verts = [];
    for (let v = -halfSize; v <= halfSize; v += step) {
      const major = Math.abs(v) % (step * 4) < 0.01 ? 0.55 : 0.22;
      verts.push(-halfSize, -2.35, v, major, halfSize, -2.35, v, major);
      verts.push(v, -2.35, -halfSize, major, v, -2.35, halfSize, major);
    }
    return new Float32Array(verts);
  }

  function buildParticles(count) {
    const data = new Float32Array(count * 4);
    const golden = Math.PI * (3 - Math.sqrt(5));
    for (let i = 0; i < count; i++) {
      const y = 1 - (i / (count - 1)) * 2;
      const rSlice = Math.sqrt(Math.max(0, 1 - y * y));
      const theta = golden * i;
      const shell = i % 3 === 0 ? 1.45 : (i % 3 === 1 ? 2.35 : 3.25);
      const jitter = 0.85 + ((i * 9301 + 49297) % 233280) / 233280 * 0.35;
      const rad = shell * jitter;
      data[i * 4] = Math.cos(theta) * rSlice * rad;
      data[i * 4 + 1] = y * rad * (i % 5 === 0 ? 1.15 : 0.78);
      data[i * 4 + 2] = Math.sin(theta) * rSlice * rad;
      data[i * 4 + 3] = ((i * 17) % 100) / 100.0;
    }
    return data;
  }

  const STATE_PALETTES = {
    standby:          { p: [0.0, 0.90, 1.0],   s: [0.0, 0.35, 0.85] },
    idle:             { p: [0.0, 0.90, 1.0],   s: [0.0, 0.35, 0.85] },
    listening:        { p: [1.0, 0.72, 0.0],   s: [1.0, 0.35, 0.0]  },
    thinking:         { p: [0.48, 0.68, 1.0],  s: [0.68, 0.32, 1.0] },
    speaking:         { p: [0.0, 1.0, 0.82],   s: [0.0, 0.70, 1.0]  },
    confirm_required: { p: [1.0, 0.16, 0.34],  s: [0.85, 0.05, 0.15] },
  };

  class JarvisHologram3D {
    constructor(canvas) {
      this.canvas = canvas;
      this.gl = canvas.getContext("webgl2", { antialias: true, alpha: true, powerPreference: "high-performance" });
      this.ultra4k = false;
      this.yaw = 0.0;
      this.pitch = 0.24;
      this.distance = 6.2;
      this.autoOrbit = true;
      this.stateMode = "standby";
      this.audioEnergy = 0.04;
      this.targetAudio = 0.04;
      this.cpuLoad = 0.15;
      this.gpuLoad = 0.15;
      this.curPrimary = [0.0, 0.9, 1.0];
      this.curSecondary = [0.0, 0.35, 0.85];
      this.fps = 60;
      this._frameCount = 0;
      this._fpsTs = performance.now();

      if (this.gl) {
        this._initGL();
        this._bindPointerControls();
      }
    }

    _initGL() {
      const gl = this.gl;
      this.coreProg = createProgram(gl, CORE_VS, CORE_FS);
      this.lineProg = createProgram(gl, LINE_VS, LINE_FS);
      this.partProg = createProgram(gl, PARTICLE_VS, PARTICLE_FS);

      // Core plasma sphere
      const sphere = buildIcosphere(0.95, 4);
      this.coreCount = sphere.count;
      this.coreVao = gl.createVertexArray();
      gl.bindVertexArray(this.coreVao);
      const vboPos = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, vboPos);
      gl.bufferData(gl.ARRAY_BUFFER, sphere.pos, gl.STATIC_DRAW);
      gl.enableVertexAttribArray(0);
      gl.vertexAttribPointer(0, 3, gl.FLOAT, false, 0, 0);
      const vboNorm = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, vboNorm);
      gl.bufferData(gl.ARRAY_BUFFER, sphere.norm, gl.STATIC_DRAW);
      gl.enableVertexAttribArray(1);
      gl.vertexAttribPointer(1, 3, gl.FLOAT, false, 0, 0);

      // Helper for 4-float (x, y, z, intensity) line VAOs
      const makeLineVao = (data, dynamic = false) => {
        const vao = gl.createVertexArray();
        gl.bindVertexArray(vao);
        const buf = gl.createBuffer();
        gl.bindBuffer(gl.ARRAY_BUFFER, buf);
        gl.bufferData(gl.ARRAY_BUFFER, data, dynamic ? gl.DYNAMIC_DRAW : gl.STATIC_DRAW);
        gl.enableVertexAttribArray(0);
        gl.vertexAttribPointer(0, 3, gl.FLOAT, false, 16, 0);
        gl.enableVertexAttribArray(1);
        gl.vertexAttribPointer(1, 1, gl.FLOAT, false, 16, 12);
        return { vao, buf, count: data.length / 4 };
      };

      this.cage = makeLineVao(buildWireframeCage(1.28));
      this.rings = [
        { ...makeLineVao(buildSegmentedRing(1.58, 72, 0.72, 6)), tilt: [0.42, 0.0, 0.2], speed: 0.45 },
        { ...makeLineVao(buildSegmentedRing(1.88, 96, 0.55, 8)), tilt: [-0.65, 0.3, -0.35], speed: -0.34 },
        { ...makeLineVao(buildSegmentedRing(2.18, 64, 0.85, 4)), tilt: [0.18, 0.0, 0.78], speed: 0.28 },
        { ...makeLineVao(buildSegmentedRing(2.52, 120, 0.42, 10)), tilt: [1.15, 0.4, -0.22], speed: -0.52 },
        { ...makeLineVao(buildSegmentedRing(2.86, 48, 0.90, 3)), tilt: [0.05, 0.0, 0.02], speed: 0.16 },
      ];
      this.grid = makeLineVao(buildHorizonGrid(18, 0.9));

      // Dynamic 3D audio spectrum ribbon (128 segments -> 256 line vertices)
      this.specSegs = 128;
      this.specData = new Float32Array(this.specSegs * 2 * 4);
      this.spectrum = makeLineVao(this.specData, true);

      // 3,200 particle nebula
      const pData = buildParticles(3200);
      this.partCount = 3200;
      this.partVao = gl.createVertexArray();
      gl.bindVertexArray(this.partVao);
      const pBuf = gl.createBuffer();
      gl.bindBuffer(gl.ARRAY_BUFFER, pBuf);
      gl.bufferData(gl.ARRAY_BUFFER, pData, gl.STATIC_DRAW);
      gl.enableVertexAttribArray(0);
      gl.vertexAttribPointer(0, 3, gl.FLOAT, false, 16, 0);
      gl.enableVertexAttribArray(1);
      gl.vertexAttribPointer(1, 1, gl.FLOAT, false, 16, 12);

      gl.bindVertexArray(null);
      gl.enable(gl.BLEND);
      gl.blendFunc(gl.SRC_ALPHA, gl.ONE);
      gl.disable(gl.DEPTH_TEST);
    }

    _bindPointerControls() {
      let dragging = false;
      let lx = 0, ly = 0;
      this.canvas.addEventListener("pointerdown", (e) => {
        dragging = true;
        lx = e.clientX;
        ly = e.clientY;
        this.autoOrbit = false;
      });
      window.addEventListener("pointerup", () => { dragging = false; });
      window.addEventListener("pointermove", (e) => {
        if (!dragging) return;
        const dx = e.clientX - lx;
        const dy = e.clientY - ly;
        lx = e.clientX;
        ly = e.clientY;
        this.yaw -= dx * 0.0055;
        this.pitch = Math.max(-0.9, Math.min(1.15, this.pitch + dy * 0.0045));
      });
      this.canvas.addEventListener("wheel", (e) => {
        e.preventDefault();
        this.distance = Math.max(3.4, Math.min(11.0, this.distance + e.deltaY * 0.004));
      }, { passive: false });
    }

    resetCamera() {
      this.yaw = 0.0;
      this.pitch = 0.24;
      this.distance = 6.2;
      this.autoOrbit = true;
    }

    setUltra4k(enabled) {
      this.ultra4k = Boolean(enabled);
      this.resize();
    }

    setTelemetry({ stateMode, audioEnergy, cpuLoad, gpuLoad }) {
      if (stateMode) this.stateMode = stateMode;
      if (typeof audioEnergy === "number") this.targetAudio = Math.min(1.0, Math.max(0.02, audioEnergy));
      if (typeof cpuLoad === "number") this.cpuLoad = Math.min(1.0, Math.max(0.0, cpuLoad));
      if (typeof gpuLoad === "number") this.gpuLoad = Math.min(1.0, Math.max(0.0, gpuLoad));
    }

    resize() {
      const rect = this.canvas.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      const dpr = window.devicePixelRatio || 1;
      let targetW, targetH;
      if (this.ultra4k) {
        const scale = Math.max(dpr, 3840 / rect.width);
        targetW = Math.min(3840, Math.round(rect.width * scale));
        targetH = Math.min(2160, Math.round(rect.height * scale));
      } else {
        targetW = Math.round(rect.width * dpr);
        targetH = Math.round(rect.height * dpr);
      }
      if (this.canvas.width !== targetW || this.canvas.height !== targetH) {
        this.canvas.width = targetW;
        this.canvas.height = targetH;
      }
    }

    render(nowMs) {
      if (!this.gl) return;
      this.resize();
      const gl = this.gl;
      const t = nowMs * 0.001;

      this._frameCount++;
      if (nowMs - this._fpsTs >= 1000) {
        this.fps = Math.round((this._frameCount * 1000) / (nowMs - this._fpsTs));
        this._frameCount = 0;
        this._fpsTs = nowMs;
      }

      // Smooth state color & audio envelope
      const pal = STATE_PALETTES[this.stateMode] || STATE_PALETTES.standby;
      for (let i = 0; i < 3; i++) {
        this.curPrimary[i] += (pal.p[i] - this.curPrimary[i]) * 0.08;
        this.curSecondary[i] += (pal.s[i] - this.curSecondary[i]) * 0.08;
      }
      this.audioEnergy += (this.targetAudio - this.audioEnergy) * 0.22;

      if (this.autoOrbit) {
        this.yaw += 0.0022;
      }

      gl.viewport(0, 0, this.canvas.width, this.canvas.height);
      gl.clearColor(0.006, 0.018, 0.038, 1.0);
      gl.clear(gl.COLOR_BUFFER_BIT);

      const aspect = this.canvas.width / Math.max(1, this.canvas.height);
      const proj = Mat4.perspective(Mat4.create(), Math.PI / 3.6, aspect, 0.1, 60.0);
      const eye = [
        Math.sin(this.yaw) * Math.cos(this.pitch) * this.distance,
        Math.sin(this.pitch) * this.distance + 0.15,
        Math.cos(this.yaw) * Math.cos(this.pitch) * this.distance,
      ];
      const view = Mat4.lookAt(Mat4.create(), eye, [0, 0, 0], [0, 1, 0]);
      const dpr = this.canvas.width / Math.max(1, this.canvas.clientWidth);

      // 1. Horizon Grid
      gl.useProgram(this.lineProg);
      gl.uniformMatrix4fv(gl.getUniformLocation(this.lineProg, "uProj"), false, proj);
      gl.uniformMatrix4fv(gl.getUniformLocation(this.lineProg, "uView"), false, view);
      gl.uniformMatrix4fv(gl.getUniformLocation(this.lineProg, "uModel"), false, Mat4.create());
      gl.uniform3fv(gl.getUniformLocation(this.lineProg, "uColor"), this.curSecondary);
      gl.uniform1f(gl.getUniformLocation(this.lineProg, "uOpacity"), 0.36);
      gl.uniform1f(gl.getUniformLocation(this.lineProg, "uFogDist"), 17.0);
      gl.bindVertexArray(this.grid.vao);
      gl.drawArrays(gl.LINES, 0, this.grid.count);

      // 2. Particle Nebula
      gl.useProgram(this.partProg);
      gl.uniformMatrix4fv(gl.getUniformLocation(this.partProg, "uProj"), false, proj);
      gl.uniformMatrix4fv(gl.getUniformLocation(this.partProg, "uView"), false, view);
      const partModel = Mat4.fromEulerScale(t * 0.04, t * 0.09, 0, 1, 1, 1);
      gl.uniformMatrix4fv(gl.getUniformLocation(this.partProg, "uModel"), false, partModel);
      gl.uniform1f(gl.getUniformLocation(this.partProg, "uTime"), t);
      gl.uniform1f(gl.getUniformLocation(this.partProg, "uAudio"), this.audioEnergy);
      gl.uniform1f(gl.getUniformLocation(this.partProg, "uDpr"), dpr);
      gl.uniform3fv(gl.getUniformLocation(this.partProg, "uPrimaryColor"), this.curPrimary);
      gl.uniform3fv(gl.getUniformLocation(this.partProg, "uSecondaryColor"), this.curSecondary);
      gl.bindVertexArray(this.partVao);
      gl.drawArrays(gl.POINTS, 0, this.partCount);

      // 3. 5 Counter-Rotating Stark Gyroscopic Rings + Wireframe Cage + 3D Spectrum Halo
      gl.useProgram(this.lineProg);
      gl.uniform1f(gl.getUniformLocation(this.lineProg, "uFogDist"), 0.0);
      const speedBoost = 1.0 + this.gpuLoad * 1.4 + this.cpuLoad * 0.8 + this.audioEnergy * 1.8;

      for (let i = 0; i < this.rings.length; i++) {
        const r = this.rings[i];
        const m = Mat4.fromEulerScale(r.tilt[0], r.tilt[1] + t * r.speed * speedBoost, r.tilt[2], 1, 1, 1);
        gl.uniformMatrix4fv(gl.getUniformLocation(this.lineProg, "uModel"), false, m);
        gl.uniform3fv(gl.getUniformLocation(this.lineProg, "uColor"), i % 2 === 0 ? this.curPrimary : this.curSecondary);
        gl.uniform1f(gl.getUniformLocation(this.lineProg, "uOpacity"), 0.82);
        gl.bindVertexArray(r.vao);
        gl.drawArrays(gl.LINES, 0, r.count);
      }

      // Wireframe Containment Cage
      const cageScale = 1.0 + this.audioEnergy * 0.14;
      const cageM = Mat4.fromEulerScale(t * 0.19, -t * 0.31, t * 0.11, cageScale, cageScale, cageScale);
      gl.uniformMatrix4fv(gl.getUniformLocation(this.lineProg, "uModel"), false, cageM);
      gl.uniform3fv(gl.getUniformLocation(this.lineProg, "uColor"), this.curPrimary);
      gl.uniform1f(gl.getUniformLocation(this.lineProg, "uOpacity"), 0.32 + this.audioEnergy * 0.3);
      gl.bindVertexArray(this.cage.vao);
      gl.drawArrays(gl.LINES, 0, this.cage.count);

      // Dynamic 3D Audio Spectrum Halo
      for (let i = 0; i < this.specSegs; i++) {
        const a0 = (i / this.specSegs) * Math.PI * 2;
        const a1 = ((i + 1) / this.specSegs) * Math.PI * 2;
        const h0 = (Math.sin(a0 * 10 + t * 8.0) * 0.5 + 0.5) * (0.08 + this.audioEnergy * 0.72);
        const h1 = (Math.sin(a1 * 10 + t * 8.0) * 0.5 + 0.5) * (0.08 + this.audioEnergy * 0.72);
        const r0 = 2.02 + h0, r1 = 2.02 + h1;
        const y0 = Math.cos(a0 * 6 - t * 5.0) * (0.04 + this.audioEnergy * 0.26);
        const y1 = Math.cos(a1 * 6 - t * 5.0) * (0.04 + this.audioEnergy * 0.26);
        const base = i * 8;
        this.specData[base]     = Math.cos(a0) * r0;
        this.specData[base + 1] = y0;
        this.specData[base + 2] = Math.sin(a0) * r0;
        this.specData[base + 3] = 0.65 + this.audioEnergy * 0.35;
        this.specData[base + 4] = Math.cos(a1) * r1;
        this.specData[base + 5] = y1;
        this.specData[base + 6] = Math.sin(a1) * r1;
        this.specData[base + 7] = 0.65 + this.audioEnergy * 0.35;
      }
      gl.bindBuffer(gl.ARRAY_BUFFER, this.spectrum.buf);
      gl.bufferSubData(gl.ARRAY_BUFFER, 0, this.specData);
      gl.uniformMatrix4fv(gl.getUniformLocation(this.lineProg, "uModel"), false, Mat4.create());
      gl.uniform3fv(gl.getUniformLocation(this.lineProg, "uColor"), this.curPrimary);
      gl.uniform1f(gl.getUniformLocation(this.lineProg, "uOpacity"), 0.92);
      gl.bindVertexArray(this.spectrum.vao);
      gl.drawArrays(gl.LINES, 0, this.spectrum.count);

      // 4. Inner Volumetric Arc Reactor Core (backface culled for crisp translucent filaments)
      gl.enable(gl.CULL_FACE);
      gl.useProgram(this.coreProg);
      const coreScale = 0.92 + this.audioEnergy * 0.14;
      const coreM = Mat4.fromEulerScale(t * 0.22, t * 0.36, 0, coreScale, coreScale, coreScale);
      gl.uniformMatrix4fv(gl.getUniformLocation(this.coreProg, "uProj"), false, proj);
      gl.uniformMatrix4fv(gl.getUniformLocation(this.coreProg, "uView"), false, view);
      gl.uniformMatrix4fv(gl.getUniformLocation(this.coreProg, "uModel"), false, coreM);
      gl.uniform3fv(gl.getUniformLocation(this.coreProg, "uCamPos"), eye);
      gl.uniform3fv(gl.getUniformLocation(this.coreProg, "uPrimaryColor"), this.curPrimary);
      gl.uniform3fv(gl.getUniformLocation(this.coreProg, "uSecondaryColor"), this.curSecondary);
      gl.uniform1f(gl.getUniformLocation(this.coreProg, "uTime"), t);
      gl.uniform1f(gl.getUniformLocation(this.coreProg, "uAudio"), this.audioEnergy);
      gl.uniform1f(gl.getUniformLocation(this.coreProg, "uLoad"), (this.cpuLoad + this.gpuLoad) * 0.5);
      gl.bindVertexArray(this.coreVao);
      gl.drawArrays(gl.TRIANGLES, 0, this.coreCount);
      gl.disable(gl.CULL_FACE);
    }
  }

  global.JarvisHologram3D = JarvisHologram3D;
})(window);

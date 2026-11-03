// Reusable Three.js viewport (renderer, PBR environment, orbit controls, grid).
import * as THREE from 'three';
import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js';
import { RoomEnvironment } from 'three/examples/jsm/environments/RoomEnvironment.js';
import { useEffect, useRef, useState } from 'react';

export interface ViewportOptions {
  grid?: boolean;
  background?: number;
  autoRotate?: boolean;
}

export class ThreeViewport {
  renderer: THREE.WebGLRenderer;
  scene = new THREE.Scene();
  camera: THREE.PerspectiveCamera;
  controls: OrbitControls;
  content = new THREE.Group();
  helpers = new THREE.Group();
  grid: THREE.GridHelper;
  key: THREE.DirectionalLight;
  private raf = 0;
  private ro: ResizeObserver;
  private container: HTMLElement;
  private onFrame = new Set<() => void>();

  constructor(container: HTMLElement, opts: ViewportOptions = {}) {
    this.container = container;
    this.renderer = new THREE.WebGLRenderer({ antialias: true, preserveDrawingBuffer: true, alpha: false });
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
    this.renderer.outputColorSpace = THREE.SRGBColorSpace;
    this.renderer.toneMapping = THREE.ACESFilmicToneMapping;
    this.renderer.toneMappingExposure = 1.05;
    this.renderer.shadowMap.enabled = true;
    this.renderer.shadowMap.type = THREE.PCFSoftShadowMap;
    container.appendChild(this.renderer.domElement);
    this.renderer.domElement.style.display = 'block';
    this.scene.background = new THREE.Color(opts.background ?? 0x0e1117);
    const pmrem = new THREE.PMREMGenerator(this.renderer);
    this.scene.environment = pmrem.fromScene(new RoomEnvironment(), 0.04).texture;
    pmrem.dispose();
    this.camera = new THREE.PerspectiveCamera(45, 1, 0.01, 2000);
    this.camera.position.set(2, 1.6, 2.6);
    this.controls = new OrbitControls(this.camera, this.renderer.domElement);
    this.controls.enableDamping = true;
    this.controls.autoRotate = !!opts.autoRotate;
    this.controls.autoRotateSpeed = 1.2;
    const key = (this.key = new THREE.DirectionalLight(0xffffff, 2.2));
    key.position.set(4, 8, 5);
    key.castShadow = true;
    key.shadow.mapSize.set(2048, 2048);
    key.shadow.camera.left = key.shadow.camera.bottom = -20;
    key.shadow.camera.right = key.shadow.camera.top = 20;
    key.shadow.camera.far = 80;
    key.shadow.bias = -0.0004;
    key.shadow.normalBias = 0.02;
    const rim = new THREE.DirectionalLight(0x88aaff, 1.0);
    rim.position.set(-5, 3, -4);
    this.scene.add(key, rim, new THREE.AmbientLight(0xffffff, 0.15));
    this.grid = new THREE.GridHelper(40, 80, 0x3a4458, 0x1f2633);
    (this.grid.material as THREE.Material).transparent = true;
    (this.grid.material as THREE.Material).opacity = 0.6;
    this.grid.visible = opts.grid !== false;
    const ground = new THREE.Mesh(new THREE.PlaneGeometry(200, 200), new THREE.ShadowMaterial({ opacity: 0.35 }));
    ground.rotation.x = -Math.PI / 2;
    ground.receiveShadow = true;
    ground.name = '__ground';
    this.scene.add(this.grid, ground, this.content, this.helpers);
    this.ro = new ResizeObserver(() => this.resize());
    this.ro.observe(container);
    this.resize();
    const loop = () => {
      this.raf = requestAnimationFrame(loop);
      this.controls.update();
      this.onFrame.forEach((f) => f());
      this.renderer.render(this.scene, this.camera);
    };
    loop();
  }

  addFrameListener(f: () => void) {
    this.onFrame.add(f);
    return () => this.onFrame.delete(f);
  }

  resize() {
    const w = Math.max(10, this.container.clientWidth);
    const h = Math.max(10, this.container.clientHeight);
    this.renderer.setSize(w, h, false);
    this.renderer.domElement.style.width = '100%';
    this.renderer.domElement.style.height = '100%';
    this.camera.aspect = w / h;
    this.camera.updateProjectionMatrix();
  }

  setContent(obj: THREE.Object3D | null, frame = true) {
    for (const c of [...this.content.children]) {
      this.content.remove(c);
      disposeObject(c);
    }
    if (obj) {
      this.content.add(obj);
      if (frame) this.frame(obj);
    }
  }

  frame(obj: THREE.Object3D) {
    const box = new THREE.Box3().setFromObject(obj);
    if (box.isEmpty()) return;
    const size = box.getSize(new THREE.Vector3());
    const center = box.getCenter(new THREE.Vector3());
    const r = Math.max(size.length() * 0.5, 0.05);
    const dist = r / Math.sin((this.camera.fov * Math.PI) / 360);
    const dir = new THREE.Vector3(0.75, 0.55, 1).normalize();
    this.camera.position.copy(center).addScaledVector(dir, dist * 1.05);
    this.camera.near = Math.max(0.001, dist / 200);
    this.camera.far = dist * 50;
    this.camera.updateProjectionMatrix();
    this.controls.target.copy(center);
    this.controls.update();
    // fit the shadow frustum to the object so texels stay small (no acne)
    const sc = this.key.shadow.camera;
    sc.left = sc.bottom = -r * 1.6;
    sc.right = sc.top = r * 1.6;
    this.key.position.copy(center).add(new THREE.Vector3(4, 8, 5).normalize().multiplyScalar(r * 4));
    this.key.target.position.copy(center);
    this.key.target.updateMatrixWorld();
    sc.near = 0.01;
    sc.far = r * 10;
    sc.updateProjectionMatrix();
    this.key.shadow.normalBias = r * 0.012;
    const gs = Math.max(4, Math.ceil(r * 4));
    this.grid.scale.setScalar(gs / 40);
  }

  snapshot(): string {
    this.renderer.render(this.scene, this.camera);
    return this.renderer.domElement.toDataURL('image/png');
  }

  dispose() {
    cancelAnimationFrame(this.raf);
    this.ro.disconnect();
    this.controls.dispose();
    this.setContent(null);
    this.renderer.dispose();
    this.renderer.domElement.remove();
  }
}

export function disposeObject(o: THREE.Object3D) {
  o.traverse((c) => {
    const m = c as THREE.Mesh;
    if (m.geometry) m.geometry.dispose();
    const mat = m.material as THREE.Material | THREE.Material[] | undefined;
    const mats = Array.isArray(mat) ? mat : mat ? [mat] : [];
    for (const x of mats) {
      const sm = x as THREE.MeshStandardMaterial;
      // textures are re-uploaded automatically if a cached one is used again
      for (const t of [sm.map, sm.normalMap, sm.roughnessMap, sm.metalnessMap, sm.emissiveMap, sm.aoMap, sm.alphaMap]) if (t && (t as THREE.CanvasTexture).isCanvasTexture) t.dispose();
      x.dispose();
    }
  });
}

export function useViewport(opts: ViewportOptions = {}) {
  const ref = useRef<HTMLDivElement>(null);
  const [vp, setVp] = useState<ThreeViewport | null>(null);
  useEffect(() => {
    if (!ref.current) return;
    let v: ThreeViewport | null = null;
    try {
      v = new ThreeViewport(ref.current, opts);
      setVp(v);
    } catch (e) {
      console.error('WebGL unavailable', e);
    }
    return () => {
      v?.dispose();
      setVp(null);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  return { ref, vp };
}

// ─── ComfyUI API-format workflow templates ──────────────────────────────────
// Each template is a node graph in ComfyUI's "API format" (Save → API Format).
// Replace checkpoint names in the Bridges panel if yours differ.

export type WorkflowId = 'text_to_concept' | 'sketch_to_render' | 'seamless_pbr' | 'image_to_3d_hunyuan' | 'image_to_3d_triposr';

export interface WorkflowParams {
  prompt: string;
  negative?: string;
  seed: number;
  width?: number;
  height?: number;
  steps?: number;
  cfg?: number;
  /** filename returned by /upload/image */
  imageName?: string;
  checkpoint?: string;
  controlnet?: string;
  denoise?: number;
  prefix?: string;
}

export const WORKFLOW_INFO: Record<WorkflowId, { label: string; needsImage: boolean; output: 'image' | 'mesh'; description: string }> = {
  text_to_concept: { label: 'Text → Concept Art', needsImage: false, output: 'image', description: 'SDXL/SD1.5 txt2img concept sheet on a neutral background.' },
  sketch_to_render: { label: 'Sketch → Render (ControlNet Scribble)', needsImage: true, output: 'image', description: 'Uses the cleaned cutout as a ControlNet scribble/lineart guide.' },
  seamless_pbr: { label: 'Seamless PBR Albedo', needsImage: false, output: 'image', description: 'Tileable albedo; the browser derives Normal/Roughness/Height/Metallic/Emissive.' },
  image_to_3d_hunyuan: { label: 'Image → 3D (Hunyuan3D-2, core nodes)', needsImage: true, output: 'mesh', description: 'ComfyUI native Hunyuan3D v2 nodes → SaveGLB.' },
  image_to_3d_triposr: { label: 'Image → 3D (TripoSR custom node)', needsImage: true, output: 'mesh', description: 'Requires ComfyUI-Flowty-TripoSR custom nodes.' },
};

const NEG = 'blurry, lowres, watermark, text, signature, deformed, cropped, jpeg artifacts';

export function buildWorkflow(id: WorkflowId, p: WorkflowParams): Record<string, unknown> {
  const ckpt = p.checkpoint ?? 'sd_xl_base_1.0.safetensors';
  const steps = p.steps ?? 28;
  const cfg = p.cfg ?? 6.5;
  const w = p.width ?? 1024;
  const h = p.height ?? 1024;
  const neg = p.negative ?? NEG;
  const prefix = p.prefix ?? 'qualia';
  switch (id) {
    case 'text_to_concept':
      return {
        '4': { class_type: 'CheckpointLoaderSimple', inputs: { ckpt_name: ckpt } },
        '5': { class_type: 'EmptyLatentImage', inputs: { width: w, height: h, batch_size: 1 } },
        '6': { class_type: 'CLIPTextEncode', inputs: { text: `${p.prompt}, game asset concept art, orthographic, centered, clean silhouette, neutral grey background, studio lighting, highly detailed`, clip: ['4', 1] } },
        '7': { class_type: 'CLIPTextEncode', inputs: { text: neg, clip: ['4', 1] } },
        '3': { class_type: 'KSampler', inputs: { seed: p.seed, steps, cfg, sampler_name: 'dpmpp_2m', scheduler: 'karras', denoise: 1, model: ['4', 0], positive: ['6', 0], negative: ['7', 0], latent_image: ['5', 0] } },
        '8': { class_type: 'VAEDecode', inputs: { samples: ['3', 0], vae: ['4', 2] } },
        '9': { class_type: 'SaveImage', inputs: { filename_prefix: `${prefix}_concept`, images: ['8', 0] } },
      };
    case 'sketch_to_render':
      return {
        '4': { class_type: 'CheckpointLoaderSimple', inputs: { ckpt_name: p.checkpoint ?? 'v1-5-pruned-emaonly.safetensors' } },
        '10': { class_type: 'LoadImage', inputs: { image: p.imageName ?? 'qualia_input.png' } },
        '11': { class_type: 'ControlNetLoader', inputs: { control_net_name: p.controlnet ?? 'control_v11p_sd15_scribble.pth' } },
        '6': { class_type: 'CLIPTextEncode', inputs: { text: `${p.prompt}, finished game asset render, PBR materials, studio lighting`, clip: ['4', 1] } },
        '7': { class_type: 'CLIPTextEncode', inputs: { text: neg, clip: ['4', 1] } },
        '12': { class_type: 'ControlNetApplyAdvanced', inputs: { positive: ['6', 0], negative: ['7', 0], control_net: ['11', 0], image: ['10', 0], strength: 0.9, start_percent: 0, end_percent: 0.85 } },
        '5': { class_type: 'EmptyLatentImage', inputs: { width: p.width ?? 768, height: p.height ?? 768, batch_size: 1 } },
        '3': { class_type: 'KSampler', inputs: { seed: p.seed, steps, cfg, sampler_name: 'euler_ancestral', scheduler: 'normal', denoise: p.denoise ?? 1, model: ['4', 0], positive: ['12', 0], negative: ['12', 1], latent_image: ['5', 0] } },
        '8': { class_type: 'VAEDecode', inputs: { samples: ['3', 0], vae: ['4', 2] } },
        '9': { class_type: 'SaveImage', inputs: { filename_prefix: `${prefix}_render`, images: ['8', 0] } },
      };
    case 'seamless_pbr':
      return {
        '4': { class_type: 'CheckpointLoaderSimple', inputs: { ckpt_name: ckpt } },
        '5': { class_type: 'EmptyLatentImage', inputs: { width: 1024, height: 1024, batch_size: 1 } },
        '6': { class_type: 'CLIPTextEncode', inputs: { text: `seamless tileable texture of ${p.prompt}, top-down flat lit albedo, no shadows, uniform, PBR base color, 4k`, clip: ['4', 1] } },
        '7': { class_type: 'CLIPTextEncode', inputs: { text: `${neg}, perspective, vignette, seams, shadows`, clip: ['4', 1] } },
        '3': { class_type: 'KSampler', inputs: { seed: p.seed, steps, cfg, sampler_name: 'dpmpp_2m', scheduler: 'karras', denoise: 1, model: ['4', 0], positive: ['6', 0], negative: ['7', 0], latent_image: ['5', 0] } },
        '8': { class_type: 'VAEDecode', inputs: { samples: ['3', 0], vae: ['4', 2] } },
        '9': { class_type: 'SaveImage', inputs: { filename_prefix: `${prefix}_albedo`, images: ['8', 0] } },
      };
    case 'image_to_3d_hunyuan':
      return {
        '1': { class_type: 'ImageOnlyCheckpointLoader', inputs: { ckpt_name: p.checkpoint ?? 'hunyuan3d-dit-v2-mv.safetensors' } },
        '2': { class_type: 'LoadImage', inputs: { image: p.imageName ?? 'qualia_input.png' } },
        '3': { class_type: 'CLIPVisionEncode', inputs: { clip_vision: ['1', 1], image: ['2', 0], crop: 'center' } },
        '4': { class_type: 'Hunyuan3Dv2Conditioning', inputs: { clip_vision_output: ['3', 0] } },
        '5': { class_type: 'EmptyLatentHunyuan3Dv2', inputs: { resolution: 3072, batch_size: 1 } },
        '6': { class_type: 'ModelSamplingAuraFlow', inputs: { model: ['1', 0], shift: 1.0 } },
        '7': { class_type: 'KSampler', inputs: { seed: p.seed, steps: p.steps ?? 30, cfg: p.cfg ?? 5, sampler_name: 'euler', scheduler: 'normal', denoise: 1, model: ['6', 0], positive: ['4', 0], negative: ['4', 1], latent_image: ['5', 0] } },
        '8': { class_type: 'VAEDecodeHunyuan3D', inputs: { samples: ['7', 0], vae: ['1', 2], num_chunks: 8000, octree_resolution: 256 } },
        '9': { class_type: 'VoxelToMeshBasic', inputs: { voxel: ['8', 0], threshold: 0.6 } },
        '10': { class_type: 'SaveGLB', inputs: { mesh: ['9', 0], filename_prefix: `mesh/${prefix}` } },
      };
    case 'image_to_3d_triposr':
      return {
        '1': { class_type: 'TripoSRModelLoader', inputs: { model: 'model.ckpt', chunk_size: 8192 } },
        '2': { class_type: 'LoadImage', inputs: { image: p.imageName ?? 'qualia_input.png' } },
        '3': { class_type: 'TripoSRSampler', inputs: { model: ['1', 0], reference_image: ['2', 0], reference_mask: ['2', 1], geometry_resolution: 256, threshold: 25 } },
        '4': { class_type: 'TripoSRViewer', inputs: { mesh: ['3', 0] } },
      };
  }
}

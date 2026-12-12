QUALIA workflows folder
=======================
Put your own ComfyUI workflows here so the bridge runs YOUR graphs (models, LoRAs, settings).

How (one time per workflow):
  1. Open the workflow in ComfyUI.
  2. Menu: Workflow -> Export (API).
  3. Drop the saved .json onto the "Setup" box of the dashboard (http://127.0.0.1:8717),
     or copy it into this folder.

Which file is used for what (matched by file name):
  *trellis* / 3d_*      -> "Send to Trellis 3D"      (default name: 3d_pixel3d_trellis2.json)
  *edit* / *flux* / *klein*  -> "Extract & Slice Outfit" (image edit with your reference photo)

The bridge fills these in automatically, whatever nodes you use:
  - the prompt text box (or the text {{PROMPT}} if you put that placeholder in a prompt field)
  - every Load Image node (reference 1, 2, ... in order)
  - seed, and width/height where a node has both
  - every "enable_prompt_upsampler" style switch is forced OFF

If no FLUX workflow is here, a built-in FLUX.2 Klein graph is used with the model files found
in your ComfyUI. If no Trellis workflow is here, the bridge asks ComfyUI for the workflow named
in qualia_bridge_config.json ("trellis_workflow"), and otherwise builds a simple local relief
mesh so the pipeline keeps moving.

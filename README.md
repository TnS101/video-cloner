# Video Cloner

Video Cloner analyzes a reference video and extracts the editing/style intelligence needed to reproduce its core behavior as an editable clone.

## Current MVP status

Reel #3 is the active production proof.

Accepted now:
- cuts + audio;
- captions with animated V3 replacements and static V2 fallback;
- native Resolve Blur Dissolve transitions.

Current work:
- core motion/VFX;
- then speed/retiming;
- then integrated Reel review and generalization.

The future Auto Editing project is a separate application layer that can consume Video Cloner's analysis/recipes and combine them with rough-cut/caption/editing systems.

## Project continuity

`PROJECT_TRACKER.xlsx` is the single project-management artifact kept in the repository. It stores the high-level roadmap, OSS/mechanism choices, progress and important project memory.

It is human-owned context, **not an autonomous agent task queue**. After each completed step, the user decides the next step and supplies the detailed request.

See `AGENTS.md` for the product-only execution rules.

## Installation

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e .
```

## Local F16/F09 reference fonts and presets

Keep downloaded preset archives and their original licences in `data/reference_library/` (ignored by Git). The local caption matcher reads preset archives with `--reference-library` and font files from directories supplied with `--font-dir`. Fonts do **not** have to be installed into Windows for Python-based visual matching.

The detector's `downloaded_or_uninstalled_face_count` counts font faces **outside** the standard Windows Fonts directories. It does **not** mean those fonts are missing or need installation. For example, the November 2026 Reel #6 scan counted 1,680 such faces because it searched all of `Downloads`, including Python-package/KaTeX resources. Do not bulk-install them. A portable project needs explicitly chosen local files, not an uncontrolled machine-wide font inventory.

Example: make the six SIL Open Font License fonts bundled with Caption Pop available as local font candidates, with their included licence files:

```powershell
Expand-Archive -LiteralPath '.\data\reference_library\caption-pop.zip' -DestinationPath '.\data\reference_library\caption_pop' -Force

# Run in the existing OCR Python environment, from the repository root:
py -3 .\scripts\analysis\detect_caption_font_candidates.py `
  --video '.\input\DIRg22nu67.mp4' `
  --caption-style '.\data\DIRg22nu67\analysis\DIRg22nu67_caption_style.json' `
  --reference-library '.\data\reference_library' `
  --font-dir "$env:WINDIR\Fonts" `
  --font-dir "$env:LOCALAPPDATA\Microsoft\Windows\Fonts" `
  --font-dir '.\data\reference_library\caption_pop\Fonts' `
  --output '.\data\DIRg22nu67\analysis\DIRg22nu67_f09_controlled_fonts.json'
```

This is a deliberately limited, reproducible candidate set for matching; it is not proof of full-style or animation fidelity. Preserve original font and preset licences. Do not commit or redistribute third-party archives, presets or fonts without checking their respective terms; presets may forbid redistribution even if bundled fonts use OFL.

## Main command

```powershell
video-cloner run `
  --project-root . `
  --local-video .\input\source.mp4 `
  --project VideoCloner `
  --target-timeline VIDEO_CLONER_SOURCE_MVP_V1
```

Use `video-cloner run-offline` when Resolve publication is not wanted.

## Development rule

Direct product implementation only. Do not create architecture/process/validation/test infrastructure unless the user explicitly requests it or the requested feature literally cannot work without it.

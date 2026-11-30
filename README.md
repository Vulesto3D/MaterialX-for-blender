# MaterialX Shader Nodes

Brings MaterialX shading into Blender until native support arrives.

![Blender 5.3+](https://img.shields.io/badge/Blender-5.3%2B-orange)
![License](https://img.shields.io/badge/license-GPL--3.0--or--later-blue)

<img width="2545" height="1341" alt="Screenshot 2026-11-25 161859" src="https://github.com/user-attachments/assets/a8d09d5d-6d1b-4632-917e-195e5d7ad2c4" />

## Features

- **Live OSL mode:** build MaterialX graphs that run directly in Cycles through Open Shading Language.
- **No-OSL mode:** bake the same graphs to Principled BSDF for use without OSL.
- **Shaders:** OpenPBR Surface, Autodesk Standard Surface, and the standard MaterialX node library.
- **Conversion:** Principled BSDF, ColorRamp, Texture Coordinate, UV Map and Image Texture nodes convert to MaterialX on export.
- **USD exchange:** export USD scenes with MaterialX materials for Houdini, Unreal Engine and other MaterialX tools, and import USD scenes that contain them.
- **UDIM:** `<UDIM>` paths work for OSL nodes and USD import and export.

## Requirements

- Blender 5.3 or newer
- OSL mode needs Cycles with Open Shading Language enabled. No-OSL mode does not.
<!-- If USD export/import or No-OSL baking needs Python packages in Blender's Python (usd-core, MaterialX), list them here with install steps. -->

## Installation

1. Download the latest zip from the [Releases](../../releases) page.
2. In Blender: **Edit > Preferences > Get Extensions**, open the drop-down at the top right and choose **Install from Disk**.
3. Select the downloaded zip and enable the add-on.

Do not unzip the file first. Blender installs the zip as is.

## Tested

Windows 11, RTX 30 Optix, Blender 5.3. Other platforms and GPUs are untested, and fixes for them aren't guaranteed, but I will try everything I can to resolve reported issues.

Known issues are listed in known_issues.txt.

## Known issues

- If ColorRamp (or other procedural/OSL nodes) does not match the expected look in the viewport or on export, add a Blender Texture Coordinate (UV) or UV Map node and connect its UV output to the node.
- OpenPBR and Standard Surface subsurface (Full BSSRDF) causes Blender to crash when Cycles OSL runs on GPU; it works on CPU. Keep OSL Subsurface set to Off when rendering on GPU.
- Houdini MaterialX nodes can work in OSL mode but not always.
- OSL image nodes with `<UDIM>` in the path: if changing the path does not update the texture in the viewport, press Apply Variant (regenerate in place) on the node. Paths without `<UDIM>` update immediately.
- When importing USD scenes, light or mesh scales can mismatch. To fix this, set import Light Intensity Scale to 1, select all objects, and multiply their scale by 100 (0.01 to 1).

## Reporting bugs

Open an [issue](../../issues) with your Blender version, OS, GPU, whether you were in OSL or No-OSL mode, and the Blender console output if there is any.

## Notes on how it works

For USD export and import and for OSL checks and batch generation, the add-on starts background Blender or Blender's bundled Python processes that run helper scripts written to Blender's temp folder. It does not call external programs and does not use the network. It reads and writes files only where you point it (USD, MaterialX and texture paths) and in the temp folder.

## License

Add-on code: GPL-3.0-or-later, see [LICENSE](LICENSE). Bundled MaterialX 1.39.5 libraries: Apache-2.0, see `libraries/LICENSE` and `libraries/THIRD-PARTY.md`.

## Acknowledgments

- **[MaterialX](https://materialx.org/)**: developed and maintained by the [Academy Software Foundation (ASWF)](https://www.aswf.io/) and the MaterialX community as an open standard for rich material and look-development data.
- **[Blender](https://www.blender.org/)**: developed by the Blender Foundation, providing the 3D creation suite, Cycles renderer, and OSL shader integration.

## AI assistance

This add-on was developed with the help of AI coding assistants. The author tests it in the environment listed above, maintains it, and is responsible for its behaviour.

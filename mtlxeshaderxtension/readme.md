# MaterialX Shader Nodes

Brings MaterialX shading into Blender until native support arrives.

## What it does

- **Live OSL mode:** build MaterialX graphs that run directly in Cycles through Open Shading Language.
- **No-OSL mode:** bake the same graphs to Principled BSDF for use without OSL.
- **Shaders:** OpenPBR Surface, Autodesk Standard Surface, and the standard MaterialX node library.
- **Conversion:** Principled BSDF, ColorRamp, Texture Coordinate, UV Map and Image Texture nodes convert to MaterialX on export.
- **USD exchange:** export USD scenes with MaterialX materials for Houdini, Unreal Engine and other MaterialX tools, and import USD scenes that contain them.
- **UDIM:** `<UDIM>` paths work for OSL nodes and USD import and export.

## Install

Edit > Preferences > Get Extensions > Install from Disk, then choose the zip.

## Tested

Windows 11, RTX 30 Optix, Blender 5.3. Other platforms and GPUs are untested, and fixes for them aren't guaranteed, but I will try everything I can to resolve reported issues.

Known issues are listed in known_issues.txt. More details and bug reports: https://github.com/Vulesto3D/MaterialX-for-blender/issues

## License

Add-on code: GPL-3.0-or-later (see `LICENSE`). Bundled MaterialX 1.39.5 libraries: Apache-2.0 (see `libraries/LICENSE` and `libraries/THIRD-PARTY.md`).

## Acknowledgments

- **[MaterialX](https://materialx.org/)**: developed and maintained by the [Academy Software Foundation (ASWF)](https://www.aswf.io/) and the MaterialX community as an open standard for rich material and look-development data.
- **[Blender](https://www.blender.org/)**: developed by the Blender Foundation, providing the 3D creation suite, Cycles renderer, and OSL shader integration.

## AI assistance

This add-on was developed with the help of AI coding assistants. The author tests it in the environment listed above, maintains it, and is responsible for its behaviour.

"""mtlxshader - MaterialX authoring (Live OSL nodes, or No OSL: bake to Principled), USD + MaterialX export and import.

__main__.py is the GUI and the registration; the logic is in common/, osl/,
legacy/, export/ and importer/. This package only forwards register()/unregister().

Install: Edit > Preferences > Get Extensions > Install from Disk (zip with
blender_manifest.toml at its root).
"""
from . import __main__ as _main


def register():
    _main.register()


def unregister():
    _main.unregister()

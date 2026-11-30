"""Loads the export/ and importer/ sub modules and binds them to the add-on API."""
import importlib

_EXTENSIONS = (("export", "export_usd"), ("importer", "import_usd"))
_MODULES = []


def _package_root():
    return __name__.rsplit(".", 2)[0]


def _load(folder, name):
    try:
        return importlib.import_module(
            "%s.%s.%s" % (_package_root(), folder, name))
    except ImportError as error:
        print("MaterialX module %s unavailable: %s" % (name, error))
        return None


def register_extensions(api_module):
    """Register export/import; they get the api module as their 'main'."""
    _MODULES.clear()
    for folder, name in _EXTENSIONS:
        module = _load(folder, name)
        if module is None:
            continue
        try:
            module.register(api_module)
            _MODULES.append(module)
        except Exception as error:
            print("MaterialX module %s failed to register: %s" % (name, error))


def unregister_extensions():
    for module in reversed(_MODULES):
        try:
            module.unregister()
        except Exception as error:
            print("MaterialX module failed to unregister:", error)
    _MODULES.clear()

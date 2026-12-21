"""Load iris-brain as the package "iris_brain" by path, the way the relay does (the folder
name has a hyphen, so it cannot be imported by name). Import this module, then use `brain`."""

import importlib.util
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_package(root=ROOT, name="iris_brain"):
    for loaded in [k for k in sys.modules if k == name or k.startswith(name + ".")]:
        del sys.modules[loaded]
    spec = importlib.util.spec_from_file_location(
        name, root / "__init__.py", submodule_search_locations=[str(root)]
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


brain = load_package()

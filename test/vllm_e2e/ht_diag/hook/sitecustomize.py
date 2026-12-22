"""Attach to the first real DeepEP import. Do not import torch before worker init."""
import importlib.machinery
import os
import sys


class Loader:
    def __init__(self, wrapped):
        self.wrapped = wrapped

    def create_module(self, spec):
        return self.wrapped.create_module(spec)

    def exec_module(self, module):
        self.wrapped.exec_module(module)
        from audit import install
        install(module.Buffer)


class Finder:
    def find_spec(self, name, path=None, target=None):
        if name != "deep_ep":
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path)
        if spec and spec.loader:
            spec.loader = Loader(spec.loader)
        return spec


if os.getenv("HT_MODE") in ("trace", "sync"):
    sys.path.append(os.path.dirname(os.path.dirname(__file__)))
    sys.meta_path.insert(0, Finder())

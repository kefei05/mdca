"""Copy the repository's canonical runtime assets into the built package."""
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py


class BuildPy(build_py):
    assets = ("grading.json", "mdca_schema.json", "docs/MDCA-graphite-review.html")

    def run(self):
        super().run()
        for source, target in self._assets():
            self.mkpath(str(target.parent))
            self.copy_file(source, str(target))

    def get_outputs(self, include_bytecode=1):
        return super().get_outputs(include_bytecode) + [
            str(target) for _, target in self._assets()
        ]

    def _assets(self):
        destination = Path(self.build_lib) / "mdca" / "_data"
        return [(source, destination / Path(source).name) for source in self.assets]


setup(cmdclass={"build_py": BuildPy})

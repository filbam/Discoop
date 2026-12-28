"""Makes `tests/fixtures/export-1.0.0/`: a real export written by discoop 1.0.0, from made-up data.

The folder is committed because the format of 1.0.0 (and 1.1.0) lacks what later exports record, and
`messages --update` has to work with it. It holds the first part of the story in `tests/fake_world.py`, exported by
`run_messages` of 1.0.0 against the fake Discord of the tests; nothing here talks to the real one. To make it again
(only after a change of that story), from the root of the repository:

    git archive 4788d98 src pyproject.toml uv.lock README.md | tar -x -C /tmp/discoop-1.0.0   # an empty folder
    (cd /tmp/discoop-1.0.0 && uv sync --no-dev)
    PYTHONPATH=tests /tmp/discoop-1.0.0/.venv/bin/python tests/fixtures/make_export_1_0_0.py

`.gitattributes` next to it keeps git from changing its line ends: the export is compared byte for byte.
"""

import shutil
import tempfile
from pathlib import Path

import discoop
from fake_world import END_OF_FIRST, World, first_part

TARGET = Path(__file__).resolve().parent / "export-1.0.0"


def main() -> None:
    assert discoop.__version__ == "1.0.0", f"this is discoop {discoop.__version__}"
    with tempfile.TemporaryDirectory() as folder:
        world = World()
        first_part(world)
        world.export(Path(folder) / "export", END_OF_FIRST)
        world.close()
        if TARGET.exists():
            shutil.rmtree(TARGET)
        shutil.copytree(Path(folder) / "export", TARGET)
    print(f"{TARGET}: {sum(1 for p in TARGET.rglob('*') if p.is_file())} files")


if __name__ == "__main__":
    main()

"""Install the Modbus libraries the installed Home Assistant pins.

Home Assistant installs what its `modbus` integration lists when it loads the
integration; a test environment has to do that itself. uv.lock only follows
our own minimum versions, so CI runs this after `uv sync`, and you need it
locally when Home Assistant pins something newer than the lock holds:

    uv run python tools/install_core_modbus.py

`uv run` puts the locked versions back unless UV_NO_SYNC=1 is set.
"""

import json
import subprocess
import sys
from importlib.metadata import distribution


def core_modbus_requirements() -> list[str]:
    """Return the requirements of Core's `modbus` manifest."""
    manifest = distribution("homeassistant").locate_file(
        "homeassistant/components/modbus/manifest.json"
    )
    return json.loads(manifest.read_text(encoding="utf-8"))["requirements"]


def main() -> None:
    """Install those requirements into the running interpreter's environment."""
    requirements = core_modbus_requirements()
    print("Core's modbus integration pins:", *requirements, flush=True)
    subprocess.run(  # noqa: S603
        [  # noqa: S607
            "uv",
            "pip",
            "install",
            "--python",
            sys.executable,
            "--only-binary",
            ":all:",
            *requirements,
        ],
        check=True,
    )


if __name__ == "__main__":
    main()

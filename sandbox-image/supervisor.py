"""Entry point of the sandbox container: `python3 -I -B -S /opt/clern/supervisor.py`.

`-I` (isolated mode) leaves the script's directory off `sys.path`, so it is added
explicitly; it is root-owned and read-only in the image.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from clern_supervisor.main import main

sys.exit(main())

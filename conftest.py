"""Make the repo root importable for the receiver-side tests.

`bt_source` has its own pyproject/pytest config and is tested separately with
`pytest` run from inside that directory, so this file stays out of its way.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

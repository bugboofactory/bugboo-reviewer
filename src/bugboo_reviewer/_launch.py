"""Start the bundled engine when installed outside Python's package directories."""
from pathlib import Path
import sys

if sys.version_info < (3, 10):
    sys.exit("Bugboo Reviewer requires Python 3.10 or later. Set BUGBOO_PYTHON to its executable.")

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
if sys.argv[1:2] == ["--internal-first-pass"]:
    del sys.argv[1]
    from bugboo_reviewer.first.sf_review.cli import main
else:
    from bugboo_reviewer.cli import main

raise SystemExit(main())

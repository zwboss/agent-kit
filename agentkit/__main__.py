import sys

if sys.version_info < (3, 9):  # never block the agent because of an old Python; say so on stderr
    sys.stderr.write('agent-kit needs Python 3.9 or newer\n')
    sys.exit(0)

from .cli import main  # noqa: E402

sys.exit(main())

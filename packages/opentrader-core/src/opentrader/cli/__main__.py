"""`python -m opentrader.cli`, as before cli.py became a package."""

from . import main

raise SystemExit(main())

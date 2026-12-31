#!/bin/sh
# Android Auto: the Apps launcher's entry for this app (app.json "exec": bin/androidauto).
# The unit's Python 2.6 runs the g80app/1 adapter; it starts the root engine itself (lib/aa_app.py).
# -B: never leave a .pyc on the card.
exec ${AA_PYTHON:-python} -B "${G80_APP_DIR:-.}/lib/aa_app.py"

#!/bin/sh
# Android Auto service: started by the Apps launcher at boot (app.json "service": bin/androidauto-service).
# cwd is /, fd 3 = g80svc/1. -B: never leave a .pyc on the card.
exec ${AA_PYTHON:-python} -B "${G80_APP_DIR:-.}/lib/aa_service.py"

#!/bin/sh
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd) || exit 1
cd -- "$here" || exit 1
if [ -x ./ShogiAnalyzer ]; then
    exec ./ShogiAnalyzer --change-engines
fi
exec python3 installer/run.py --change-engines

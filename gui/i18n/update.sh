#!/bin/sh
# Refresh the .ts files from the code (keeps existing translations) and build the .qm files.
# Needs qt6-tools (lupdate, lrelease).
set -e
cd "$(dirname "$0")/.."
BIN=/usr/lib/qt6/bin
LUPDATE=$(command -v lupdate6 || command -v pyside6-lupdate || echo $BIN/lupdate)
LRELEASE=$(command -v lrelease6 || command -v pyside6-lrelease || echo $BIN/lrelease)
TS=""
for l in ar ru tr es fr de pt_BR zh_CN ja hi fa; do TS="$TS i18n/waterforce_$l.ts"; done
"$LUPDATE" -no-obsolete waterforce_gui.py -ts $TS
"$LUPDATE" -pluralonly -no-obsolete waterforce_gui.py -ts i18n/waterforce_en.ts
for f in i18n/*.ts; do "$LRELEASE" "$f"; done

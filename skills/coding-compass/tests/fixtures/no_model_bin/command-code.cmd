@echo tests must not start a real model; put a fake first on PATH or set COMMANDCODE_BIN 1>&2
"stub-node.exe" "stub-index.mjs" %*
@exit /b 3

#!/bin/sh
# Nuitka invokes musl's ldd on extension modules outside a Python process.
# Supply the Python symbols they normally obtain from the running interpreter.
set -eu
: "${VPN_SUB_MUSL_LIBPYTHON:?missing musl libpython for dependency scanning}"
export LD_PRELOAD="$VPN_SUB_MUSL_LIBPYTHON${LD_PRELOAD:+:$LD_PRELOAD}"
exec /usr/bin/ldd "$@"

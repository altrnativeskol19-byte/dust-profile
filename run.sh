#!/bin/sh
set -eu

kit_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
python="$kit_dir/runtime/python/bin/python3"

if [ -x "$python" ] && "$python" -IB -c 'import sys' >/dev/null 2>&1; then
    exec "$python" -IB "$kit_dir/collect.py" "$@"
fi

if command -v python3 >/dev/null 2>&1 &&
    python3 -IB -c 'import sys; sys.exit(sys.version_info < (3, 9))' >/dev/null 2>&1; then
    exec python3 -IB "$kit_dir/collect.py" "$@"
fi

printf '%s\n' 'Нужен комплект Debian со встроенным Python для архитектуры этой машины.' >&2
printf '%s\n' 'Распакуйте его в локальную папку, где разрешён запуск программ.' >&2
exit 2

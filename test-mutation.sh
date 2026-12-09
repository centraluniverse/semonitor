#!/bin/sh
# SPDX-License-Identifier: AGPL-3.0-or-later
#
# Copyright (C) 2026 Olliver Schinagl <oliver@schinagl.nl>

set -eu

if [ "${DEBUG_TRACE_SH:-}" = 'true' ] || \
   [ "${DEBUG_TRACE_SH:-}" != "${DEBUG_TRACE_SH:+${DEBUG_TRACE_SH#*"$(basename "${0}")"*}}" ]; then
	set -x
fi

VENV="${VENV:-.venv}"

cd "$(dirname "${0}")"

if ! command -v python3 > '/dev/null' 2>&1; then
	echo "python3 is required to create the virtualenv" >&2
	exit 1
fi

if ! "${VENV}/bin/python" --version > '/dev/null' 2>&1; then
	python3 -m venv --clear "${VENV}"
fi
"${VENV}/bin/python" -m pip install --quiet --upgrade pip
"${VENV}/bin/python" -m pip install --quiet --upgrade --group 'mutation'

# mutmut never prunes files that were removed since the last run, so stale tests
# from another commit break collection. MUTATION_KEEP=true resumes instead.
if [ "${MUTATION_KEEP:-}" != 'true' ] && [ -d 'mutants' ]; then
	rm -f -r 'mutants/'
fi

if [ -n "${MUTATION_BASE:-}" ]; then
	_changed="$(git diff --name-only --diff-filter='d' "${MUTATION_BASE}...HEAD" -- \
	            'conversion/*.py' 'se/*.py' 'utilities/*.py' 'semonitor.py' | \
	            sed -e 's|\.py$||' -e 's|/|.|g' -e 's|$|.*|' | \
	            grep -v '__init__')" || true
	while IFS= read -r _pattern; do
		if [ -n "${_pattern}" ]; then
			set -- "${@}" "${_pattern}"
		fi
	done << EOF_CHANGED
${_changed}
EOF_CHANGED
	if [ "${#}" -eq 0 ]; then
		echo "Nothing to mutate, no source file differs from ${MUTATION_BASE}."
		exit 0
	fi
fi

"${VENV}/bin/mutmut" run "${@}"

_failed="$("${VENV}/bin/mutmut" results | grep -E ': (survived|no tests|timeout|suspicious|segfault)$')" || true
if [ -n "${_failed}" ]; then
	echo "${_failed}" >&2
	exit 1
fi

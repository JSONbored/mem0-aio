#!/usr/bin/env bash
# Bring bundled Qdrant storage up to the shipped minor version one step at a time.
#
# Qdrant reads storage written by the previous minor version only, so a store left by
# an older image has to pass through every minor release in between. The image ships
# each intermediate Qdrant (STEP_MINORS) beside the current one; this runs each step
# that the store still needs on loopback until it reports ready, stops it cleanly so
# the migrated store is flushed, and records the step in a marker beside the data.
# Images before this script carried Qdrant 1.17 (since 2026-03-29) or 1.18, which
# both write no marker, so a store without one starts the chain at 1.18; Qdrant 1.18
# opens 1.18 storage as is.
set -euo pipefail

storage="${QDRANT__STORAGE__STORAGE_PATH:-/mem0/storage}"
marker="${storage}/.aio-qdrant-version"
current_minor="1.20"
step_minors=(1.18 1.19)
step_root="/usr/local/lib/mem0-aio"
step_port=6339

minor_number() {
	local minor="${1#1.}"
	printf '%s' "${minor%%.*}"
}

run_step() {
	local minor="$1"
	local dir="${step_root}/qdrant-${minor}"
	local pid=""
	echo "[mem0-aio] Migrating bundled Qdrant storage through ${minor} before starting ${current_minor}"
	(
		cd "${dir}"
		export QDRANT__SERVICE__HOST=127.0.0.1
		export QDRANT__SERVICE__HTTP_PORT="${step_port}"
		export QDRANT__SERVICE__GRPC_PORT="$((step_port + 1))"
		export QDRANT__SERVICE__ENABLE_STATIC_CONTENT=false
		exec ./qdrant
	) &
	pid=$!
	for _ in $(seq 1 600); do
		if curl -fsS "http://127.0.0.1:${step_port}/readyz" >/dev/null 2>&1; then
			kill -TERM "${pid}"
			wait "${pid}" || true
			return 0
		fi
		if ! kill -0 "${pid}" 2>/dev/null; then
			wait "${pid}" || true
			echo "[mem0-aio] Qdrant ${minor} could not open this store. Storage written before Qdrant 1.17 must first be upgraded with an older mem0-aio image." >&2
			return 1
		fi
		sleep 1
	done
	kill -TERM "${pid}" || true
	wait "${pid}" || true
	echo "[mem0-aio] Qdrant ${minor} did not report ready within 600 seconds." >&2
	return 1
}

if [[ ! -d "${storage}/collections" ]] || [[ -z "$(ls -A "${storage}/collections" 2>/dev/null)" ]]; then
	printf '%s\n' "${current_minor}" >"${marker}"
	exit 0
fi

reached="$(tr -d '[:space:]' <"${marker}" 2>/dev/null || true)"
if [[ ! ${reached} =~ ^1\.[0-9]+$ ]]; then
	reached="1.17"
fi
for minor in "${step_minors[@]}"; do
	if (("$(minor_number "${minor}")" <= "$(minor_number "${reached}")")); then
		continue
	fi
	run_step "${minor}"
	printf '%s\n' "${minor}" >"${marker}"
	reached="${minor}"
done
printf '%s\n' "${current_minor}" >"${marker}"

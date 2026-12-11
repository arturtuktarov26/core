#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

python=.venv/bin/python
nats_server=data/local-runtime/bin/nats-server
if [[ ! -x "$python" ]]; then
    printf '%s\n' 'Python 3.12 не найден в .venv. Установите зависимости по README.' >&2
    exit 1
fi
if [[ ! -x "$nats_server" ]]; then
    nats_server="$(command -v nats-server || true)"
    if [[ -z "$nats_server" ]]; then
        printf '%s\n' 'Установите nats-server или поместите его в data/local-runtime/bin/.' >&2
        exit 1
    fi
fi

mkdir -p data/models/{vad,stt,tts} data/logs data/local-runtime/{cache,jetstream}
export NATS_URL=nats://127.0.0.1:4222
export XDG_CACHE_HOME="$PWD/data/local-runtime/cache"
export PYTHONUNBUFFERED=1

"$nats_server" -a 127.0.0.1 -p 4222 -js -sd data/local-runtime/jetstream \
    >>data/logs/local-nats.log 2>&1 &
pids=("$!")
services=(nats)

cleanup() {
    for pid in "${pids[@]}"; do
        kill "$pid" 2>/dev/null || true
    done
    wait || true
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

for service in vad stt mind tts; do
    "$python" -m "worker_$service.main" >>"data/logs/local-$service.log" 2>&1 &
    pids+=("$!")
    services+=("$service")
done

printf '%s\n' 'NATS, VAD, STT, Mind и TTS запускаются. Логи в data/logs/local-*.log.'
while sleep 1; do
    for index in "${!pids[@]}"; do
        if ! kill -0 "${pids[$index]}" 2>/dev/null; then
            service="${services[$index]}"
            printf 'Сервис %s завершился. Последние строки лога:\n' "$service" >&2
            tail -n 15 "data/logs/local-$service.log" >&2
            exit 1
        fi
    done
done

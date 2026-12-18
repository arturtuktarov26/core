# Запуск на сервере

Нужны Docker Engine, Docker Compose v2 и доступ в интернет для загрузки образов и моделей. Выполняйте команды из корня репозитория.

## 1. Подготовка

```bash
cp -n .env.example .env
mkdir -p data/models/vad data/models/stt data/models/tts data/cache/tts data/logs data/dialogues
```

## 2. Сборка и запуск

```bash
docker compose config --quiet && docker compose up -d --build
```

## 3. Проверка

```bash
docker compose ps
docker compose logs -f vad stt mind tts
```

При первом запуске модели скачаются автоматически. Дождитесь сообщения «запущен и готов к работе» от каждого из четырёх воркеров. Чтобы выйти из просмотра логов, нажмите Ctrl+C. Сервисы продолжат работать.

## 4. Подключение бэкенда

| Где запущен бэкенд | HTTP TTS | NATS |
|---|---|---|
| На хосте | `http://127.0.0.1:8080` | `nats://127.0.0.1:4222` |
| В контейнере в общей сети Compose `bots-net` | `http://tts:8080` | `nats://nats:4222` |

Адреса указаны для стандартных портов. Если бэкенд запущен в отдельном Compose-проекте, подключите его контейнер к сети этого проекта. Внутри контейнера `127.0.0.1` указывает на сам контейнер.

### Озвучка для IVR — `POST /api/v1/tts/synthesize`

Для статусов заявок и мероприятий бэкенд передаёт готовый текст и сохраняет WAV из ответа. Пример запроса с хоста:

```bash
curl --fail --show-error http://127.0.0.1:8080/api/v1/tts/synthesize \
  -H 'Content-Type: application/json' \
  --data '{"text":"Ваша заявка принята в работу.","format":"wav","sample_rate":8000}' \
  --output speech.wav
```

| Поле | Тип | Требования |
|---|---|---|
| `text` | строка | Обязательно, от 1 до 2000 символов после удаления пробелов по краям |
| `format` | строка | Можно пропустить. Поддерживается только `wav` |
| `sample_rate` | целое число | `8000`, `24000` или `48000` Гц. По умолчанию `24000` |

Дополнительные поля запрещены. При `200 OK` тело ответа содержит бинарный WAV до 16 МиБ, PCM 16 бит, моно. Заголовки ответа:

```http
Content-Type: audio/wav
Content-Disposition: attachment; filename="speech.wav"
Cache-Control: no-store
```

При ошибке POST-запроса проверьте HTTP-код и поле `error` в JSON, например `{"error":"invalid_request"}`.

| HTTP | `error` | Причина |
|---|---|---|
| 400 | `invalid_request` | Невалидный JSON или параметры |
| 413 | `body_too_large` / `audio_too_large` | Превышен размер запроса или WAV |
| 415 | `expected_json` | Требуется `Content-Type: application/json` |
| 429 | `busy` | Все места для синтеза заняты |
| 503 | `synthesis_failed` | Ошибка синтеза |
| 504 | `timeout` | Истекло время синтеза, по умолчанию 60 секунд |

### Входящий звонок через NATS

**1. Подготовьте подписки.** Для каждого звонка создайте уникальный `call_id`, например UUID. Подпишитесь на `audio.out.<call_id>` и `calls.control`, затем выполните `flush()`. В общем канале управления фильтруйте сообщения по `call_id`. Приветствие может прийти до ответа на запрос запуска.

**2. Отправьте NATS Request в `calls.control`** с JSON в UTF-8. Для синхронизации с телефонной линией используйте следующий режим:

```json
{
  "call_id": "abc-123",
  "action": "start_call",
  "extra": {"playback_events": true, "barge_in": false}
}
```

Обязательны только `call_id` и `action`. Без `extra` оба флага выключены. При `playback_events: true` бэкенд должен подтверждать воспроизведение каждой реплики по шагу 4.

Ответ VAD подтверждает готовность принимать звук. Mind автоматически запускает приветствие.

```json
{"status":"ok","audio_topic":"audio.in.abc-123"}
```

**3. Передавайте звук через NATS Publish.** Формат сообщения в обе стороны — JSON-заголовок в UTF-8, один байт перевода строки (`0x0A`), затем PCM без WAV-заголовка. Разделяйте сообщение только по первому переводу строки.

| Канал | Направление | PCM 16 бит, little-endian, моно |
|---|---|---|
| `audio_topic` из ответа VAD | Бэкенд → VAD | 16 кГц, кадры по 512 сэмплов (1024 байта, 32 мс) |
| `audio.out.abc-123` | TTS → бэкенд | Целая реплика, частота в `extra.sample_rate`, по умолчанию 24 кГц |

Пример отправки кадра абонента через Python и nats-py:

```python
import json

# playing_id — playback_id реплики, которая сейчас звучит на линии, или None.
header = json.dumps({"call_id": call_id, "playback_id": playing_id}).encode()
await nc.publish(audio_topic, header + b"\n" + pcm_frame)
```

При `barge_in: false` VAD обрабатывает кадры с заполненным `playback_id` как тишину. Сразу после окончания реплики передавайте `null`. Для перебивания включите `barge_in: true` вместе с `playback_events: true` и передавайте отдельный поток голоса абонента с подавлением эха.

**4. Подтверждайте воспроизведение.** Возьмите `playback_id` из JSON-заголовка реплики в `audio.out.<call_id>`. В момент фактического начала и окончания звука на линии опубликуйте в `calls.control` два отдельных сообщения:

```json
{"call_id":"abc-123","action":"playback_started","playback_id":"xyz-456"}
```

```json
{"call_id":"abc-123","action":"playback_finished","playback_id":"xyz-456"}
```

При ошибке воспроизведения отправьте `playback_failed` с теми же идентификаторами. Если подтверждение не придёт вовремя, Mind запросит перевод на оператора.

**5. Обрабатывайте команды Mind в `calls.control`.**

| `action` | Действие бэкенда |
|---|---|
| `stop_playback` | Остановить реплику по `playback_id`, убрать её из очереди и игнорировать запоздавшее аудио. Если она уже звучала, отправить `playback_finished` после остановки |
| `transfer_to_operator` | Перевести звонок на оператора |
| `disconnect` | Завершить звонок |

Если абонент положил трубку, опубликуйте в `calls.control`:

```json
{"call_id":"abc-123","action":"stop_call"}
```

После завершения или перевода звонка прекратите передачу аудио и снимите подписки этого звонка.

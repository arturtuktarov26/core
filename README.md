# 112bots
## Запуск
```bash
cp .env.example .env
mkdir -p data/models/vad data/models/stt data/models/tts data/logs

docker compose build   # ~20 мин при первой сборке
docker compose up -d
```

Модели скачиваются автоматически при первом старте (~700 МБ суммарно).

### Запуск без Docker на macOS

Установите [uv](https://docs.astral.sh/uv/getting-started/installation/) и [NATS Server](https://docs.nats.io/running-a-nats-service/introduction/installation). NATS Server можно поместить в `data/local-runtime/bin/nats-server` или добавить в `PATH`.

```bash
uv venv --python 3.12
uv pip install -r worker_vad/requirements.txt -r worker_stt/requirements.txt -r worker_mind/requirements.txt -r worker_tts/requirements.txt sounddevice
bash local_stack.sh
```

Сервисы запускаются на хосте с JetStream на `127.0.0.1:4222`. Дождитесь готовности всех воркеров в `data/logs/local-*.log` и откройте тестовый звонок из другого терминала командой `./.venv/bin/python local_voice.py`. Остановка `local_stack.sh` завершает запущенные им процессы.

## Минимальные ресурсы

| | CPU | RAM | Диск |
|---|---|---|---|
| Вся система | ~4 core | ~4 ГБ | ~10 ГБ |

## Локальный тестовый звонок с микрофона

Запустите штатные сервисы проекта по инструкции выше. Анализатор должен быть запущен отдельно и подключён к тому же NATS. При запуске воркеров в Docker установите зависимости клиента из корня проекта в окружении с Python 3.12:

```bash
python3.12 -m venv .venv
./.venv/bin/python -m pip install 'nats-py>=2.14.0' 'numpy<2' 'pydantic>=2.12.5' 'pydantic-settings>=2.13.1' sounddevice
```

Запустите звонок командой `./.venv/bin/python local_voice.py`.

Клиент подключается по `NATS_URL` и ведёт себя как телефонный шлюз. Он передаёт звук с микрофона в штатный VAD и проигрывает ответы штатного TTS. По умолчанию адрес NATS — `nats://localhost:4222`.

После приветствия опишите проблему, продиктуйте адрес, подтвердите его и назовите имя или скажите «пропустить». В терминале видны распознанные реплики, исход звонка и подтверждение, что сообщение для анализатора появилось на `dialogue.new`. Для завершения звонка раньше нажмите Ctrl+C.

Разрешите доступ к микрофону, если операционная система запросит его. Для проверки перебивания запустите:

```bash
./.venv/bin/python local_voice.py --barge-in
```

Используйте наушники и начните отвечать на вопрос, пока он звучит. Локальное проигрывание остановится, а ответ пройдёт через VAD и STT. В обычном режиме микрофон обрабатывается как тишина только во время проигрывания.

### Проверка уведомления о статусе заявки

```bash
./.venv/bin/python local_voice.py --scenario ticket_status --ticket-number 001234 --status "В работе"
```

Для проверки достаточно указать `--scenario ticket_status`. Клиент сам подставит эти тестовые значения. Ответьте «да», чтобы повторить сообщение, затем «нет», чтобы завершить звонок. Бот повторяет статус до двух раз. После первого непонятного ответа или молчания он уточняет вопрос, после второго прощается.

## NATS-каналы

### `calls.control` — управление звонками
JSON (`ControlMessage`). Все участники слушают этот канал.

```json
{ "call_id": "abc-123", "timestamp": 1711234567.0, "action": "start_call", "extra": {} }
```

| `action` | Кто шлёт | Что значит |
|---|---|---|
| `start_call` | **Бэкенд** | Новый звонок. VAD подписывается на `audio.in.<call_id>`, Mind произносит приветствие |
| `stop_call` | **Бэкенд** | Абонент бросил трубку. Сервисы чистят ресурсы |
| `disconnect` | **Mind** | Диалог завершён — бэкенд должен повесить трубку |
| `transfer_to_operator` | **Mind** | Перевести на живого оператора |
| `mute_vad` | **TTS** | В прежнем протоколе VAD заглушается на `extra.duration` секунд |
| `user_speech_start` | **VAD** | Абонент начал говорить |
| `playback_started` | **Бэкенд** | Фраза с указанным `playback_id` начала звучать |
| `playback_finished` | **Бэкенд** | Фраза с указанным `playback_id` закончила звучать |
| `playback_failed` | **Бэкенд / TTS** | Фразу с указанным `playback_id` не удалось синтезировать, доставить или проиграть |
| `stop_playback` | **Mind** | Остановить или пропустить фразу с указанным `playback_id` |

**Начать звонок** (с `request` — получить имя топика для аудио):
```python
reply = await nc.request("calls.control",
    '{"call_id":"abc-123","action":"start_call","extra":{}}'.encode(), timeout=5)
# {"status": "ok", "audio_topic": "audio.in.abc-123"}
```

### Выбор сценария

По умолчанию Mind регистрирует обращение (`registration`). Для уведомления отправьте на `calls.control` запрос с временными полями карточки:

```json
{
  "call_id": "test-123",
  "action": "start_call",
  "extra": {
    "scenario": "ticket_status",
    "playback_events": true,
    "payload": {"ticket_number": "001234", "status": "В работе"}
  }
}
```

Для каждого звонка нужен уникальный `call_id`. Номер задаётся строкой до 24 символов из цифр с возможными разделителями `-` и `/`. Статус — русскоязычный текст для озвучивания до 100 символов. Формат задаёт `TicketCard` в `shared/schemas.py`. Шлюз должен подтверждать проигрывание каждой реплики. При ошибке данных VAD отвечает `{"status":"error","error":"invalid_payload"}`.

Перед запуском звонка подпишитесь на `notification.result` (настройка `NOTIFICATION_RESULT_SUBJECT`) и фильтруйте сообщения по `call_id`. Mind публикует результат через Core NATS. Уведомления обходят очередь регистрации `dialogue.new`.

```json
{"call_id":"test-123","scenario":"ticket_status","ticket_number":"001234","status":"В работе","outcome":"played","playback_completed":true}
```

`playback_completed` означает, что шлюз подтвердил окончание хотя бы одной фразы со статусом. Возможные исходы — `played`, `interrupted`, `transferred`, `timeout`, `tts_failed`, `playback_failed`, `invalid_payload`.

### Синхронизация проигрывания и перебивание

1. До отправки `start_call` подпишитесь на `audio.out.<call_id>` и `calls.control` и выполните `await nc.flush()`. Передайте `"playback_events": true` в `extra` сообщения `start_call`, чтобы включить протокол подтверждения проигрывания.
2. Возьмите `playback_id` из JSON-заголовка `audio.out.<call_id>`. Публикуйте события по фактическому началу и концу проигрывания на телефонной линии. Событие окончания после полной фразы запускает ожидание ответа или завершение звонка. При ошибке отправляйте `playback_failed`. Если подтверждение не поступит, Mind запросит перевод на оператора. Предельное ожидание задают `MIND_PLAYBACK_START_TIMEOUT` и `MIND_PLAYBACK_FINISH_TIMEOUT`.
3. Включайте `"barge_in": true` в `extra` при подаче отдельного входящего звука абонента с подавлением эха. Продолжайте передавать микрофон во время проигрывания. Если абонент начнёт говорить во время вопроса, Mind отправит `stop_playback`. Прервите вывод этой фразы, удалите её из очереди и пропустите её аудио, если оно поступит позже. Для уже начатой фразы отправьте `playback_finished` после остановки.
4. Для режима без перебивания указывайте в заголовке каждого кадра `audio.in.<call_id>` поле `playback_id`, пока фраза реально звучит. Кадры с этим полем VAD обрабатывает как тишину, а кадры после окончания фразы принимает сразу. При включённом перебивании VAD принимает и помеченные кадры.

```json
{ "call_id": "abc-123", "action": "playback_finished", "playback_id": "id-из-заголовка-audio.out" }
```

Вызовы с `extra: {}` продолжают работать по прежнему протоколу.

---

### `audio.in.<call_id>` — аудио от абонента в VAD
**Бинарный формат:** `<JSON>\n<PCM int16 bytes>`  
PCM: **16000 Гц, моно, int16**, чанки по **512 сэмплов (~32 мс)**

```python
import json, numpy as np
from shared.schemas import AudioMetadata

meta = AudioMetadata(call_id=call_id).model_dump_json().encode()
payload = meta + b"\n" + pcm_int16_chunk.tobytes()
await nc.publish(f"audio.in.{call_id}", payload)
```

---

### `audio.out.<call_id>` — синтезированное аудио от TTS
**Бинарный формат:** `<JSON>\n<PCM int16 bytes>`  
PCM: **24000 Гц, моно, int16**

```python
meta_bytes, audio_bytes = msg.data.split(b"\n", 1)
meta = json.loads(meta_bytes)
# meta["extra"]["audio_duration"] — длительность в секундах
pcm = np.frombuffer(audio_bytes, dtype=np.int16)
```

---

### `dialogue.new` — завершённый диалог для анализатора

Mind сохраняет диалог и публикует его в поток JetStream `EDS_DIALOGUES`. Канал и поток настраиваются через `EDS_DIALOGUE_SUBJECT` и `EDS_DIALOGUE_STREAM`.

```json
{
  "call_id": "abc-123",
  "completed_dialogue": "Оператор: Расскажите, по какому вопросу вы звоните.\nЗаявитель: В доме нет отопления."
}
```

## Что делает бэкенд

1. Подписаться на `audio.out.<call_id>` и `calls.control`
2. Входящий звонок → `request` на `calls.control` с `start_call`, затем проигрывать полученное аудио (24 кГц)
3. Гнать аудио абонента в `audio.in.<call_id>` чанками (16 кГц, int16)
4. Слушать `calls.control` на `disconnect` / `transfer_to_operator`
5. Абонент бросил трубку → `stop_call` в `calls.control`

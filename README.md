# 112bots
## Запуск
```bash
cp .env.example .env
mkdir -p data/models/vad data/models/stt data/models/tts data/logs

docker compose build   # ~20 мин при первой сборке
docker compose up -d
```

Модели скачиваются автоматически при первом старте (~700 МБ суммарно).

## Минимальные ресурсы

| | CPU | RAM | Диск |
|---|---|---|---|
| Вся система | ~4 core | ~4 ГБ | ~10 ГБ |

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
| `mute_vad` | **TTS** | Бот говорит, VAD глохнет на `extra.duration` секунд |
| `user_speech_start` | **VAD** | Абонент начал говорить |

**Начать звонок** (с `request` — получить имя топика для аудио):
```python
reply = await nc.request("calls.control",
    '{"call_id":"abc-123","action":"start_call","extra":{}}'.encode(), timeout=5)
# {"status": "ok", "audio_topic": "audio.in.abc-123"}
```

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

### `incidents.new` — готовая анкета
Публикуется один раз в конце успешного диалога, **перед** `disconnect`.

```json
{
  "call_id": "abc-123",
  "data": {
    "incident_desc": "пожар в жилом доме",
    "address": "ул. Ленина, 15",
    "caller_name": "Иванов Иван",
    "additional_info": "люди заблокированы"
  }
}
```

## Что делает бэкенд

1. Входящий звонок → `request` на `calls.control` с `start_call`
2. Подписаться на `audio.out.<call_id>` → проигрывать абоненту (24 кГц)
3. Гнать аудио абонента в `audio.in.<call_id>` чанками (16 кГц, int16)
4. Слушать `calls.control` на `disconnect` / `transfer_to_operator`
5. Слушать `incidents.new` → сохранять анкету
6. Абонент бросил трубку → `stop_call` в `calls.control`

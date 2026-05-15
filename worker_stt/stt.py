import sherpa_onnx
import queue
import threading
import time
from loguru import logger

from shared.settings import settings
from shared.schemas import AudioMetadata


class STTModule:
    def __init__(
        self,
    ):
        self.audio_queue = queue.Queue()

        self.sample_rate = settings.stt_rate
        self.chunk = settings.stt_chunk
        self.device = settings.stt_device
        self.num_threads = settings.stt_num_threads
        self.feature_dim = settings.stt_feature_dim

        logger.info(f"Инициализация STTModule. Загрузка модели на {self.device}...")
        model_dir = settings.stt_model_dir
        
        if not model_dir.exists():
            import os
            import tarfile
            import urllib.request
            
            logger.info(f"STT модель не найдена в {model_dir}. Скачиваем...")
            model_dir.parent.mkdir(parents=True, exist_ok=True)
            
            archive_path = model_dir.parent / "stt_model.tar.bz2"
            
            try:
                urllib.request.urlretrieve(settings.stt_model_url, archive_path)
                logger.info("Архив скачан, распаковка...")
                
                with tarfile.open(archive_path, "r:bz2") as tar:
                    tar.extractall(path=model_dir.parent)
                
                os.remove(archive_path)
                logger.success(f"STT модель успешно установлена: {model_dir}")
            except Exception as e:
                logger.error(f"Ошибка при скачивании STT модели: {e}")
                raise

        self.transcriptor = sherpa_onnx.OfflineRecognizer.from_transducer(
            tokens=f"{model_dir}/tokens.txt",
            encoder=f"{model_dir}/encoder.int8.onnx",
            decoder=f"{model_dir}/decoder.onnx",
            joiner=f"{model_dir}/joiner.onnx",
            num_threads=self.num_threads,
            sample_rate=self.sample_rate,
            feature_dim=self.feature_dim,
            model_type="nemo_transducer",
            provider=self.device,
        )
        logger.success("STT успешно загружен!")

        self.on_result_callback = None

    def _worker(self):
        while True:
            item = self.audio_queue.get()
            if item is None:
                logger.info(
                    "STT воркер получил команду на завершение (None). Остановка..."
                )
                break

            full_speech, meta = item

            logger.debug(
                f"Начато распознавание аудио-фрагмента ({len(full_speech)} сэмплов)"
            )
            s = self.transcriptor.create_stream()
            s.accept_waveform(self.sample_rate, full_speech)

            infer_start = time.time()
            self.transcriptor.decode_stream(s)
            infer_time = time.time() - infer_start

            text = s.result.text.strip()

            duration = len(full_speech) / self.sample_rate

            if text:
                logger.info(
                    f"Распознано [{round(duration, 1)}с]: {text} (Инференс: {round(infer_time, 3)}с)"
                )
            else:
                logger.info(
                    f"STT возвращенный пустой текст [{round(duration, 1)}s] (Инференс: {round(infer_time, 3)}s)"
                )

            if self.on_result_callback:
                if isinstance(meta, AudioMetadata):
                    meta.extra["infer_time"] = infer_time
                    meta.extra["stt_duration"] = duration
                else:
                    meta["infer_time"] = str(infer_time)
                    meta["stt_duration"] = str(duration)
                self.on_result_callback(text, meta)

            self.audio_queue.task_done()

    def start_worker(self):
        logger.info("Запуск фонового STT воркера...")
        self.worker_thread = threading.Thread(target=self._worker, daemon=True)
        self.worker_thread.start()

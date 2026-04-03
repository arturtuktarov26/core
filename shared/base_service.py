import asyncio
from typing import Optional
from loguru import logger

from shared.nats import NatsClient
from shared.settings import settings


class BaseMicroservice:
    def __init__(self, name: str):
        self.name = name
        self.nats_url = settings.nats_url
        self.nats_client = NatsClient(self.nats_url)
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        await self.nats_client.connect()
        await self.setup()

        logger.success(f"Микросервис {self.name} запущен и готов к работе.")
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            pass
        finally:
            await self.shutdown()

    async def setup(self) -> None:
        """Метод для подписок и инициализации."""
        pass

    async def shutdown(self) -> None:
        """Очистка базовых ресурсов"""
        logger.info(f"Остановка микросервиса {self.name}...")
        await self.nats_client.close()

    def publish_sync(self, subject: str, payload: bytes) -> None:
        """Безопасная публикация сообщения из синхронного потока (thread)."""
        if self._loop and self._loop.is_running():
            coro = self.nats_client.publish(subject, payload)
            future = asyncio.run_coroutine_threadsafe(coro, self._loop)

            def on_done(f):
                try:
                    f.result()
                except Exception as e:
                    logger.error(f"Ошибка при публикации в NATS ({subject}): {e}")

            future.add_done_callback(on_done)
        else:
            logger.warning(f"Event loop не запущен, сообщение в {subject} отброшено.")

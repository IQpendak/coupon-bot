"""Сервісний шар застосунку: зовнішні інтеграції та фонові задачі.

Модулі:
    * :mod:`services.admitad_api` — async-клієнт Admitad Marketing API і
      синхронізація купонів із базою даних;
    * :mod:`services.scheduler` — ``AsyncIOScheduler`` з задачею синхронізації
      купонів та задачею закінчення VIP-підписок.

Підмодулі імпортуються явно, щоб не тягнути aiohttp/APScheduler зайвий раз::

    from services.admitad_api import AdmitadClient
    from services.scheduler import create_scheduler
"""

__all__ = ["admitad_api", "scheduler"]

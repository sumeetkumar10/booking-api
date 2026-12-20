import logging

from app.core.config import Environment, Settings


def configure_logging(settings: Settings) -> None:
    level = logging.DEBUG if settings.environment == Environment.LOCAL else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )

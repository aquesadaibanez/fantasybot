import os

from . import config
from .telegram import load_env

load_env(os.path.join(config.ROOT, ".env"))

from .cli import main  # noqa: E402

main()

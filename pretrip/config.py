import os

import yaml

DEFAULT_PATH = os.environ.get("CONFIG_PATH", "config.yaml")


def load(path=None):
    with open(path or DEFAULT_PATH) as f:
        return yaml.safe_load(f)

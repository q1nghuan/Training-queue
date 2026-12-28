"""Offline fixtures. Never read the working queue, live settings or saved destinations."""

import json

from training_transfer import Location
import training_watch as watch


DESTINATIONS = [
    Location("models-a", "gpu-test", "/models/a"),
    Location("models-b", "gpu-test", "/models/b"),
]


def demo_values(obj):
    return json.loads(json.dumps(obj).replace("REPLACE_", "test-"))


def demo_config():
    cfg = demo_values(watch.settings(watch.CONFIG))
    cfg.update(learning_url="https://learning.invalid", auth_url="https://auth.invalid")
    return cfg

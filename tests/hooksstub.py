"""Shared helpers of the hook tests (``test_hooks*.py``)."""

from __future__ import annotations


def _set_cfg(**kw: object) -> None:
    from command_center import config

    cfg = config.load_config()
    for key, value in kw.items():
        setattr(cfg, key, value)
    config.save_config(cfg)

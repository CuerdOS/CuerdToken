#!/usr/bin/env python3
# -*- coding: utf-8 -*-
#
# config.py — CuerdToken configuration helpers

import json
import os
from pathlib import Path

CONFIG_FILE = Path.home() / '.config' / 'cuerdtoken' / 'config.json'
_DEFAULT_CONFIG: dict = {"language": "en"}


def ensure_config_dir() -> None:
    """Create the configuration directory if it does not exist."""
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)


def save_config(config: dict) -> None:
    """Persist *config* to disk atomically."""
    ensure_config_dir()
    tmp = CONFIG_FILE.with_suffix('.tmp')
    try:
        tmp.write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding='utf-8')
        tmp.replace(CONFIG_FILE)
    except Exception as exc:
        # Clean up the temp file if the rename failed.
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        raise exc


def load_config() -> dict:
    """Load configuration from disk.  Returns defaults on any error."""
    try:
        return json.loads(CONFIG_FILE.read_text(encoding='utf-8'))
    except (FileNotFoundError, json.JSONDecodeError):
        return dict(_DEFAULT_CONFIG)

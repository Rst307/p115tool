"""Sync the Telegram extension over a freshly built native Vue federation graph.

Run `npm --prefix frontend run build` first. The shared copier rebinds hashed
imports and publishes source fingerprints for both native and Telegram UI.
"""
from copy_native_ui import copy


def build():
    copy()


if __name__ == '__main__':
    build()

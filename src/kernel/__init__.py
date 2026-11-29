"""Counterread kernel: one store, typed tools, and the legacy importer.

Only ``kernel.store`` runs SQL against the kernel database. ``kernel.legacy_import``
reads the old database read-only and writes through the store.
"""

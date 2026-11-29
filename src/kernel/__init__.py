"""Counterread kernel: one store and typed tools.

Only ``kernel.store`` runs SQL against the kernel database. ``kernel.legacy_sync``
reads recent transcripts from the old database read-only and writes through the store.
"""

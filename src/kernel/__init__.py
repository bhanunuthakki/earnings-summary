"""Counterread kernel: one store and typed tools.

Only ``kernel.store`` runs SQL against the kernel database. ``kernel.legacy`` holds the
one-time cutover copies: it reads the old database read-only and writes through the store.
"""

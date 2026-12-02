"""Conversion agent: a self-correcting, guard-railed loop that turns MIGCONV-TODOs into reviewed patches.

The model only ever *proposes*. Patches are written under ``<out>/proposals/`` and applied by a
named human with ``migconv agent apply --approve <id> --approver NAME --execute``.
"""

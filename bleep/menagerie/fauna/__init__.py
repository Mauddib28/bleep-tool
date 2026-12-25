"""``fauna`` — shared, non-creature command grammars for the menagerie.

Unlike the sibling packages under :mod:`bleep.menagerie` (each a *creature* exporting an
``ENTRY``), ``fauna`` holds vendor/common framing grammars that more than one creature may
build on. It therefore has **no** ``ENTRY`` and is intentionally skipped by
:func:`bleep.menagerie.discover` (see the ``fauna`` guard there).

First grammar: :mod:`bleep.menagerie.fauna.bc55` — the ``BC<cmd><len>…0x55`` LED frame
grammar extracted from the SymphonyLight codec.
"""

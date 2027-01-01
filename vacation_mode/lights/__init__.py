"""Presence lighting (code name "lived-in lights"): an evening lighting routine that runs only while the lodge is away.

``plan`` builds and checks the evening plan (pure), ``clock`` knows the lodge's
time zone, ``house`` reads and writes Home Assistant, ``engine`` runs the
night and ``worker`` is its one background thread.
"""

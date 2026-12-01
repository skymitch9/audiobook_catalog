"""Transcribe one audiobook, in chunks, as a job command of the queue's ready worker.

Self-contained on purpose: nothing here imports app/, because the image holds this
folder and nothing else. The pipeline imports ``check`` from here, so that the
machine that makes a transcript and the machine that accepts it judge it by one rule.
"""

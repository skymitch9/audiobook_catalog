"""A small library with the SHAPE of faster-whisper 1.2.1: which function calls which, through
which name, with what state. Written for the tests, not copied. It decides everything in its
own simple way, but like the original each result depends on where in the BOOK a window is
(offsets cut to hundredths), on which windows are in a batch together and on what the batch
before left behind, so a chunked run that gets one of them wrong gives other words.

The sound is the text: a word is a run of one constant sample value (see _transcribe_fakes).
tests/test_transcribe_library.py asks the original.
"""

__version__ = "1.2.1"

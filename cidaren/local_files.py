"""Bounded retries for Windows file sharing conflicts on local reads and renames."""

import errno
import os
import time


def retry_file_access(operation):
    delays = (.01, .02, .04, .08, .16)
    for attempt in range(len(delays) + 1):
        try:
            return operation()
        except OSError as exc:
            winerror = getattr(exc, 'winerror', None)
            # CRT-backed open() may return only EACCES; replace() retains the Windows code.
            busy = winerror in {5, 32, 33} or (winerror is None and exc.errno == errno.EACCES)
            if os.name != 'nt' or not busy or attempt == len(delays):
                raise
            time.sleep(delays[attempt])

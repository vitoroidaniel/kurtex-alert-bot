"""Single-host polling exclusion. Fail closed in deployed environments.

This guards a shared SQLite volume only. Multi-service polling requires a
distributed lease and must not be enabled until that is implemented.
"""
from pathlib import Path
import logging
import os
logger=logging.getLogger(__name__)

def acquire(data_dir,*,required=True):
    handle=None
    try:
        import fcntl
        path=Path(data_dir)/".kurtex-bot.lock"
        path.parent.mkdir(parents=True,exist_ok=True)
        handle=path.open("a+")
        fcntl.flock(handle.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        handle.seek(0)
        handle.truncate()
        handle.write(str(os.getpid()))
        handle.flush()
        return handle
    except BlockingIOError:
        if handle is not None:handle.close()
        logger.critical("Another bot process already owns the polling lock.")
        return None
    except (ImportError,OSError):
        if handle is not None:handle.close()
        if required:
            logger.critical("Unable to guarantee single-instance bot polling; refusing startup.")
            return None
        logger.warning("Single-instance lock unavailable in local development.")
        return True

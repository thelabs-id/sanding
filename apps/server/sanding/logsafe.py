"""Exception logging without exception text.

Exception messages can carry personal data: a database driver quotes the offending values
("Key (title)=(...) already exists"), and a validation error can echo input. Logs keep the
exception type and the code location (file, line, function), never the message or variables.
"""

import logging
import traceback


class ScrubExceptions(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.exc_info and record.exc_info[1] is not None:
            kind, error, tb = record.exc_info
            frames = "".join(f'  File "{f.filename}", line {f.lineno}, in {f.name}\n'
                             for f in traceback.extract_tb(tb))
            chain: list[str] = []
            cause = error.__cause__ or error.__context__
            while cause is not None and len(chain) < 5:
                chain.append(type(cause).__name__)
                cause = cause.__cause__ or cause.__context__
            record.msg = f"{record.getMessage()}\n{kind.__name__ if kind else 'Exception'}" + (
                f" (from {', '.join(chain)})" if chain else "") + f"\n{frames}".rstrip()
            record.args, record.exc_info, record.exc_text = None, None, None
        return True


def install(*loggers: logging.Logger) -> None:
    """On the given loggers' handlers, or the root handlers when none are given."""
    for logger in loggers or (logging.getLogger(),):
        logger.addFilter(ScrubExceptions())
        for handler in logger.handlers:
            handler.addFilter(ScrubExceptions())

"""Dispatch of log records to the handlers registered in the mount table.

This module contains the :class:`DispatcherMixin`, which builds the record associated with a
logging call and emits it to every handler attached to the shared :class:`~loguru._core.Core`.
The mount table itself (handlers addition and removal) lives in :mod:`loguru._core` and is
manipulated through the public methods of :class:`~loguru._logger.Logger`.
"""

import functools
import sys
from multiprocessing import current_process
from os.path import basename, splitext
from threading import current_thread

from ._colorizer import Colorizer, raise_formatting_error
from ._contextvars import ContextVar
from ._datetime import aware_now
from ._recattrs import RecordException, RecordFile, RecordLevel, RecordProcess, RecordThread

if sys.version_info >= (3, 14):
    from string import templatelib

    def is_template(obj):
        return isinstance(obj, templatelib.Template)

else:

    def is_template(obj):
        return False


start_time = aware_now()

context = ContextVar("loguru_context", default={})


@functools.lru_cache(maxsize=256)
def _split_filename(co_filename):
    file_name = basename(co_filename)
    return file_name, splitext(file_name)[0]


class DispatcherMixin:
    """Mixin providing the record construction and emission logic of the logger."""

    @staticmethod
    def _template_to_string(template):

        def item_to_string(item):
            if isinstance(item, templatelib.Interpolation):
                if isinstance(item.value, templatelib.Template):
                    return DispatcherMixin._template_to_string(item.value)
                return format(templatelib.convert(item.value, item.conversion), item.format_spec)
            return item

        return "".join(item_to_string(item) for item in template)

    def _log(self, level, from_decorator, options, message, args, kwargs):
        # Imported lazily so that monkeypatching "loguru._logger.get_frame" keeps replacing the
        # frame retrieval function used while dispatching the log records.
        from . import _logger

        core = self._core

        if not core.handlers:
            return

        try:
            level_id, level_name, level_no, level_icon = core.levels_lookup[level]
        except (KeyError, TypeError):
            if isinstance(level, str):
                raise ValueError("Level '%s' does not exist" % level) from None
            if not isinstance(level, int):
                raise TypeError(
                    "Invalid level, it should be an integer or a string, not: '%s'"
                    % type(level).__name__
                ) from None
            if level < 0:
                raise ValueError(
                    "Invalid level value, it should be a positive integer, not: %d" % level
                ) from None
            cache = (None, "Level %d" % level, level, " ")
            level_id, level_name, level_no, level_icon = cache
            core.levels_lookup[level] = cache

        if level_no < core.min_level:
            return

        exception, depth, record, lazy, colors, raw, capture, patchers, extra = options

        try:
            frame = _logger.get_frame(depth + 2)
        except ValueError:
            f_globals = {}
            f_lineno = 0
            co_name = "<unknown>"
            co_filename = "<unknown>"
        else:
            f_globals = frame.f_globals
            f_lineno = frame.f_lineno or 0  # Can be None, see python/cpython#89726.
            co_name = frame.f_code.co_name
            co_filename = frame.f_code.co_filename

        try:
            name = f_globals["__name__"]
        except KeyError:
            name = None

        try:
            if not core.enabled[name]:
                return
        except KeyError:
            enabled = core.enabled
            if name is None:
                status = core.activation_none
                enabled[name] = status
                if not status:
                    return
            else:
                dotted_name = name + "."
                for dotted_module_name, status in core.activation_list:
                    if dotted_name[: len(dotted_module_name)] == dotted_module_name:
                        if status:
                            break
                        enabled[name] = False
                        return
                enabled[name] = True

        current_datetime = aware_now()

        file_name, module_name = _split_filename(co_filename)
        thread = current_thread()
        process = current_process()
        elapsed = current_datetime - start_time

        if exception:
            if isinstance(exception, BaseException):
                type_, value, traceback = (type(exception), exception, exception.__traceback__)
            elif isinstance(exception, tuple):
                type_, value, traceback = exception
            else:
                type_, value, traceback = sys.exc_info()
            exception = RecordException(type_, value, traceback)
        else:
            exception = None

        if is_template(message):
            message = self._template_to_string(message)

        log_record = {
            "elapsed": elapsed,
            "exception": exception,
            "extra": {**core.extra, **context.get(), **extra},
            "file": RecordFile(file_name, co_filename),
            "function": co_name,
            "level": RecordLevel(level_name, level_no, level_icon),
            "line": f_lineno,
            "message": str(message),
            "module": module_name,
            "name": name,
            "process": RecordProcess(process.ident, process.name),
            "template": str(message),
            "thread": RecordThread(thread.ident, thread.name),
            "time": current_datetime,
        }

        if lazy:
            args = [arg() for arg in args]
            kwargs = {key: value() for key, value in kwargs.items()}

        if capture and kwargs:
            log_record["extra"].update(kwargs)

        if record:
            if "record" in kwargs:
                raise TypeError(
                    "The message can't be formatted: 'record' shall not be used as a keyword "
                    "argument while logger has been configured with '.opt(record=True)'"
                )
            kwargs.update(record=log_record)

        if colors:
            if args or kwargs:
                colored_message = Colorizer.prepare_message(message, args, kwargs)
            else:
                colored_message = Colorizer.prepare_simple_message(str(message))
            log_record["message"] = colored_message.stripped
        elif args or kwargs:
            colored_message = None
            try:
                log_record["message"] = message.format(*args, **kwargs)
            except (KeyError, IndexError, AttributeError, ValueError) as e:
                raise_formatting_error(e)
        else:
            colored_message = None

        if core.patcher:
            core.patcher(log_record)

        for patcher in patchers:
            patcher(log_record)

        for handler in core.handlers.values():
            handler.emit(log_record, level_id, from_decorator, raw, colored_message)

#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-
from os.path import exists, getsize, isdir, expanduser, splitext
from os import kill, getpid, dup, dup2, fdopen
from sys import argv, stdin, stdout, stderr
from traceback import print_exc
from re import sub, fullmatch
from shlex import split
from io import BytesIO
from glob import glob
import gzip
import time

try:
    from signal import CTRL_C_EVENT as SIGINT
except Exception:
    from signal import SIGINT

"""
    This class wraps opening a file for reading or appending, possibly in a
    Gzipped format if the name says so.
    
    It is a substitute for argparse.FileType, which doesn't provide automatic
    Gzipping. It is to be instancied and then passed to the "type =" argument
    of "ArgumentParser.add_argument".
"""


class FileType:
    """
    :param mode: "r", "rb", "a", "ab"
    """

    def __init__(self, mode):

        self.mode = mode

    """
        :param path: A path to the disk, the file will be considered GZipped
            if if contains ".gz"
    """

    def __call__(self, path):

        path = expanduser(path)
        mode = self.mode

        if path == '/dev/stdout' and 'a' in mode:
            mode = mode.replace('a', 'w')

        if path == '-':
            if 'r' in mode:
                file_obj = stdin.buffer if 'b' in mode else stdin
            else:
                file_obj = fdopen(
                    dup(stdout.fileno()), 'wb' if 'b' in mode else 'w'
                )
                dup2(stderr.fileno(), stdout.fileno())

            file_obj.appending_to_file = False

            return file_obj

        elif path[-3:] != '.gz':
            file_obj = open(path, mode)

        else:
            file_obj = gzip.open(path, {'r': 'rt', 'a': 'at'}.get(mode, mode))

        file_obj.appending_to_file = bool(exists(path) and getsize(path))

        return file_obj


"""
    Same as above, but only for reading, and may accept an hex string instead
    of a path
"""


class FileOrHexStringType(FileType):
    def __init__(self):

        self.mode = 'rb'

    def __call__(self, path):

        hex_string = sub(r'\s', '', path)

        is_valid_hex = (
            len(hex_string) % 2 == 0
            and fullmatch(r'[a-fA-F0-9]+', hex_string) is not None
        )

        if not exists(expanduser(path)) and is_valid_hex:
            return BytesIO(bytes.fromhex(hex_string))

        else:
            return super().__call__(path)


_ROTATE_COMPOUND_EXTS = (
    '.pcap.dlf.gz',
    '.pcap.dlf',
    '.pcap.gz',
    '.dlf.gz',
    '.pcap',
    '.dlf',
    '.gz',
)


def is_rotatable_path(path):
    return bool(path) and isinstance(path, str) and path not in ('-', '/dev/stdout')


def _split_capture_ext(path):
    lower = path.lower()
    for ext in _ROTATE_COMPOUND_EXTS:
        if lower.endswith(ext):
            return path[: -len(ext)], path[-len(ext) :]
    return splitext(path)


def format_rotated_path(path_template, tm=None, suffix=0):
    expanded = expanduser(path_template)
    tm = time.localtime() if tm is None else tm
    if '%' in expanded:
        rendered = time.strftime(expanded, tm)
    else:
        stem, ext = _split_capture_ext(expanded)
        rendered = '%s_%s%s' % (stem, time.strftime('%Y%m%d_%H%M%S', tm), ext)
    if suffix and suffix > 0:
        stem, ext = _split_capture_ext(rendered)
        rendered = '%s_%d%s' % (stem, suffix, ext)
    return rendered


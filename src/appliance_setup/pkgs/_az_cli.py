#!/usr/bin/python

# This module is wrapper around az cli command execution
# az_cli and az_cli_with_retries are two functions which
# can be used to execute az commands.

import os, subprocess, logging
from ._utils import bytes_to_string

def _az_command(*args):
    cmd = 'az ' + ' '.join(args)
    if logging.getLogger().isEnabledFor(logging.DEBUG):
        cmd += ' --debug'
    logging.debug(f'Executing command {cmd}')
    return cmd


def az_cli_with_error_output(*args):
    result = subprocess.run(_az_command(*args), shell=True, capture_output=True)
    stderr = result.stderr.decode('UTF-8', errors='replace')
    if result.returncode:
        return None, stderr, result.returncode
    return bytes_to_string(result.stdout), stderr, 0


def az_cli (*args):
    res = None
    try:
        cmd = _az_command(*args)
        try:
            res = subprocess.check_output(cmd, shell=True)
        except subprocess.CalledProcessError as e:
            logging.error(bytes_to_string(e.output))
            return res, 1
        res = bytes_to_string(res)
    except Exception as e:
        logging.exception(e)
        return res, 1
    return res, 0

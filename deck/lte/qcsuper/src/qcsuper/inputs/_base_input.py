#!/usr/bin/env python3
# -*- encoding: Utf-8 -*-
from threading import current_thread, main_thread, Thread
from struct import pack, unpack, unpack_from, calcsize
from logging import debug, info, warning, error
from threading import Condition, Event, Lock
from traceback import format_exc
from time import localtime, monotonic, sleep, time
from os.path import exists
from subprocess import run
from shutil import which
from struct import pack
import signal

from ..modules._enable_log_mixin import (
    EnableLogMixin,
    LOG_CONFIG_RETRIEVE_ID_RANGES_OP,
    LOG_CONFIG_SET_MASK_OP,
    LOG_CONFIG_SUCCESS_S,
    LOG_TYPE_NAMES,
    build_log_mask,
)
from ..modules.cli import CommandLineInterface
from ..protocol.messages import *

LOG_CONFIG_DISABLE_OP = 0

MSG_EXT_SUBCMD_SET_ALL_RT_MASKS = 5
MSG_LVL_NONE = 0

DIAG_OPCODE_ERRORS = (
    DIAG_BAD_CMD_F,
    DIAG_BAD_PARM_F,
    DIAG_BAD_LEN_F,
    DIAG_BAD_MODE_F,
    DIAG_BAD_SPC_MODE_F,
    DIAG_BAD_SEC_MODE_F,
    DIAG_BAD_TRANS_F,
)

"""
    With QCSuper, one or more modules can read/write to a Diag device or
    read from dump files. They do so through exactly one input (USB modem,
    phone...).
    
    An input is materialized through a class. All inputs will inherit from
    this base class.
"""


class BaseInput:
    def __init__(self):

        self.modules = []  # Instances for running modules

        self.modules_already_initialized = (
            False  # Whether these instances have been initialized yet
        )

        """
            Inter-thread context used for dispatching responses, when the
            self.send_recv() response is called
        """

        self.event_diag_response_received = Condition()

        self.raw_diag_response = None
        self._pending_req_opcode = None
        self._pending_response_matcher = None
        self._response_ready = False

        self.DIAG_TIMEOUT = 5
        self.DIAG_MAX_RETRANSMITS = 3
        self.DEINIT_TIMEOUT = 2.5

        """
            Shutdown event sent from background threads to the main thread.
            
            Sent at most twice, when the shutdown is initially request and when
            the deinitialization is done.
        """

        self.shutdown_event = Condition()

        self.program_is_terminating = False

        self.read_thread_did_shutdown = False

        """
            Locks to ensure that an input is written to once at a time, and
            that a given module is deinitialized once at a time
        """

        self.input_send_lock = Lock()

        self.deinitialization_lock = Lock()

        self.modules_lock = Lock()

        self.log_mask_lock = Lock()

        self._dispatch_lock = Lock()

        # Built-in rotation state (configured via --rotate-interval or SIGHUP)
        self.rotate_interval = None
        self._rotation_wake = Event()
        self._rotation_stop = Event()
        self._rotation_requested = False
        self._rotation_thread = None

        # Session-level Diag log mask state owned centrally by BaseInput
        self._log_type_to_mask_bitsize = None
        self._active_log_masks = {}
        self._logs_disabled_baseline = False

        # Thread identifier of _read_thread so remove_module() never blocks
        # synchronously on send_recv() from inside the read loop.
        self._read_thread_ident = None

    """
        add_module: Add a module to self.modules.
    """

    def add_module(self, module):

        with self.modules_lock:
            self.modules.append(module)

        # Call the "on_init" callback if the initial step where we initialize
        # all modules was already taken (because we're adding a module through
        # the interactive prompt)

        if self.modules_already_initialized:
            self._init_single_module(module, sync_log_masks=True)

    """
        Processing loop.
        
        QCSuper uses a concurrency model where only the main threads performs
        reads on the input source, triggering callbacks in the modules.
        
        * The "on_init" callback from modules is called from a background thread
          once and may block (waiting to obtain responses to requests from the
          main thread, using the "send_recv" method which uses a thread
          synchronization primitive to enable notification).
        
        * The "on_message" and "on_log" callbacks from modules are called from
          the main thread when receiving Diag frames and may not block.
        
        * The "on_deinit" callback from modules is called from the main or
          background thread once and may not block.
    """

    def run(self):

        prev_sigterm = None
        installed_sigterm = False
        prev_sighup = None
        installed_sighup = False

        self._rotation_stop.clear()
        self._rotation_wake.clear()
        self._rotation_requested = False
        self._rotation_thread = None

        with self.shutdown_event:
            try:
                if (
                    hasattr(signal, 'SIGTERM')
                    and current_thread() is main_thread()
                ):
                    def _handle_sigterm(signum, frame):
                        if not self.program_is_terminating:
                            raise KeyboardInterrupt

                    prev_sigterm = signal.signal(
                        signal.SIGTERM, _handle_sigterm
                    )
                    installed_sigterm = True

                if (
                    hasattr(signal, 'SIGHUP')
                    and current_thread() is main_thread()
                ):
                    def _handle_sighup(signum, frame):
                        if not self.program_is_terminating:
                            self._rotation_requested = True
                            self._rotation_wake.set()

                    prev_sighup = signal.signal(
                        signal.SIGHUP, _handle_sighup
                    )
                    installed_sighup = True

                if self.modules:
                    # Initalize modules sequentially in the initialization
                    # thread, triggering the "on_init" callback from modules

                    Thread(target=self._init_modules, daemon=True).start()

                    # Perform all reads in the read thread, propagating to the "on_log"
                    # and "on_message" callbacks from modules

                    Thread(target=self._read_thread, daemon=True).start()

                    if self._has_rotation_support():
                        self._rotation_thread = Thread(
                            target=self._rotation_loop, daemon=True
                        )
                        self._rotation_thread.start()

                    self.shutdown_event.wait()

            except KeyboardInterrupt:
                # The main thread stops when the user hits Ctrl+C, receives
                # SIGTERM, or there is no more active module and the last call
                # to diag_input.remove_module() wakes up the main thread.

                pass

            except Exception:
                error(format_exc())

            finally:
                self.program_is_terminating = True

                if installed_sighup:
                    signal.signal(signal.SIGHUP, prev_sighup)
                    installed_sighup = False

                self._rotation_stop.set()
                self._rotation_wake.set()
                if (
                    self._rotation_thread is not None
                    and self._rotation_thread.is_alive()
                ):
                    self._rotation_thread.join(timeout=1.0)
                self._rotation_thread = None

                try:
                    # Flush and close file-backed output modules before any
                    # remote DIAG teardown so buffered capture data is persisted
                    # even if the modem stalls or socket EOF already occurred.
                    self._flush_and_close_modules()

                    with self.deinitialization_lock:
                        with self.modules_lock:
                            modules_remain = len(self.modules) > 0

                    if not self.read_thread_did_shutdown and modules_remain:
                        Thread(target=self._deinit_modules, daemon=True).start()

                        self.shutdown_event.wait(timeout=self.DEINIT_TIMEOUT)
                    elif modules_remain:
                        self._finalize_modules_locally()

                    # When the daemon thread holding a terminal CLI is present, an abrupt
                    # shutdown may break the state of the terminal (suppress echo). Avoid
                    # this by restoring the TTY's state.

                    if which('stty'):
                        run(['stty', 'sane'])

                    # Apply any further actions to clean up the Input class's

                    self.__del__()
                finally:
                    if installed_sigterm:
                        signal.signal(signal.SIGTERM, prev_sigterm)

    def _has_rotation_support(self):
        if self.rotate_interval is not None and self.rotate_interval > 0:
            return True
        with self.modules_lock:
            return any(
                hasattr(m, 'can_rotate') and m.can_rotate()
                for m in self.modules
            )

    def _rotation_loop(self):
        interval = (
            float(self.rotate_interval)
            if self.rotate_interval is not None and self.rotate_interval > 0
            else None
        )
        next_rotate = (monotonic() + interval) if interval is not None else None

        while not self._rotation_stop.is_set() and not self.program_is_terminating:
            timeout = None
            if next_rotate is not None:
                timeout = max(0.0, next_rotate - monotonic())
            woken = self._rotation_wake.wait(timeout=timeout)
            if self._rotation_stop.is_set() or self.program_is_terminating:
                break
            if woken:
                self._rotation_wake.clear()
            now = monotonic()
            should_rotate = False
            if self._rotation_requested:
                self._rotation_requested = False
                should_rotate = True
            elif next_rotate is not None and now >= next_rotate:
                should_rotate = True
            if should_rotate:
                try:
                    self.rotate_modules()
                except Exception:
                    error(format_exc())
                if interval is not None:
                    next_rotate = monotonic() + interval

    def rotate_modules(self):
        if self.program_is_terminating:
            return []
        with self._dispatch_lock:
            if self.program_is_terminating:
                return []
            with self.modules_lock:
                rotatable = [
                    m
                    for m in self.modules
                    if hasattr(m, 'can_rotate') and m.can_rotate()
                ]
            if not rotatable:
                return []

            tm = localtime()
            suffix = 0
            while True:
                candidates = [
                    m.next_rotation_path(tm=tm, suffix=suffix)
                    for m in rotatable
                ]
                collision = any(
                    cand is None
                    or cand == getattr(m, 'current_path', None)
                    or exists(cand)
                    for m, cand in zip(rotatable, candidates)
                )
                if not collision:
                    break
                suffix += 1

            rotated_paths = []
            for module, new_path in zip(rotatable, candidates):
                try:
                    res = module.rotate(new_path)
                    if res:
                        rotated_paths.append(res)
                except Exception:
                    error(format_exc())

            if rotated_paths:
                info('Rotated capture files: ' + ', '.join(rotated_paths))
            return rotated_paths

    def _read_thread(self):

        self._read_thread_ident = current_thread().ident
        try:
            self.read_loop()

        except Exception:
            error(format_exc())

        finally:
            self._read_thread_ident = None
            with self.shutdown_event:
                self.read_thread_did_shutdown = True

                self.shutdown_event.notify()

    """
        _init_modules: if the current input is a Diag device to which we can
        send messages, send Diag commands to disable preexisting logging,
        then call the "on_init" method for each module and program the unioned
        log masks in a single batched pass.

        Must be called in another thread than the main thread (which is reserved
        for reading on the Diag device).
    """

    def _init_modules(self):

        try:
            if hasattr(self, 'send_request'):
                disable_opcode, disable_payload = self.send_recv(
                    DIAG_LOG_CONFIG_F,
                    pack('<3xI', LOG_CONFIG_DISABLE_OP),
                    accept_error=True,
                )

                disable_header_spec = '<3xII'
                disable_header_size = calcsize(disable_header_spec)
                disable_succeeded = False
                if (
                    disable_opcode == DIAG_LOG_CONFIG_F
                    and len(disable_payload) >= disable_header_size
                ):
                    disable_op, disable_status = unpack_from(
                        disable_header_spec, disable_payload
                    )
                    disable_succeeded = (
                        disable_op == LOG_CONFIG_DISABLE_OP
                        and disable_status == LOG_CONFIG_SUCCESS_S
                    )
                with self.log_mask_lock:
                    self._logs_disabled_baseline = disable_succeeded

                self.send_recv(
                    DIAG_EXT_MSG_CONFIG_F,
                    pack(
                        '<BxxI', MSG_EXT_SUBCMD_SET_ALL_RT_MASKS, MSG_LVL_NONE
                    ),
                    accept_error=True,
                )

                with self.modules_lock:
                    initial_modules = list(self.modules)

                cli_modules = []
                for module in initial_modules:
                    if isinstance(module, CommandLineInterface):
                        cli_modules.append(module)
                    else:
                        self._init_single_module(module, sync_log_masks=False)

                self.modules_already_initialized = True
                self._sync_log_masks()

                for module in cli_modules:
                    self._init_single_module(module, sync_log_masks=False)
            else:
                self.modules_already_initialized = True

        except Exception:
            error(format_exc())

            with self.shutdown_event:
                self.shutdown_event.notify()

    def _init_single_module(self, module, sync_log_masks=True):

        # Don't call "on_init" if the current input isn't a Diag device we
        # can send messages to

        if not hasattr(self, 'send_request'):
            return

        init_failed = False

        if hasattr(module, 'on_init'):
            try:
                # Initialize the module by calling the "on_init" callback.

                module.on_init()

            except Exception:
                init_failed = True
                error(format_exc())
                self.remove_module(module)

            finally:
                # Once "on_init" has been done running, deregister the module if it
                # does not have asynchronous callbacks.

                if not init_failed and (
                    not hasattr(module, 'on_log')
                    and not hasattr(module, 'on_message')
                ):
                    self.remove_module(module)

        if (
            sync_log_masks
            and not init_failed
            and isinstance(module, EnableLogMixin)
        ):
            with self.modules_lock:
                still_registered = module in self.modules
            if still_registered:
                self._sync_log_masks()

    def _retrieve_log_id_ranges(self):

        opcode, payload = self.send_recv(
            DIAG_LOG_CONFIG_F,
            pack('<3xI', LOG_CONFIG_RETRIEVE_ID_RANGES_OP),
            accept_error=True,
        )

        if opcode != DIAG_LOG_CONFIG_F:
            warning(
                'Warning: log range retrieval returned %s (expected DIAG_LOG_CONFIG_F)'
                % message_id_to_name.get(opcode, opcode)
            )
            return False

        header_spec = '<3xII'
        header_size = calcsize(header_spec)
        ranges_size = calcsize('<16I')

        if len(payload) < header_size:
            warning(
                'Warning: truncated DIAG_LOG_CONFIG_F range reply: got %d bytes (minimum %d)'
                % (len(payload), header_size)
            )
            return False

        operation, status = unpack_from(header_spec, payload)

        if operation != LOG_CONFIG_RETRIEVE_ID_RANGES_OP:
            warning(
                'Warning: unexpected DIAG_LOG_CONFIG_F range operation %d (expected %d)'
                % (operation, LOG_CONFIG_RETRIEVE_ID_RANGES_OP)
            )
            return False

        if status != LOG_CONFIG_SUCCESS_S:
            warning(
                'Warning: log operation %d resulted in status %d'
                % (operation, status)
            )
            return False

        if len(payload) < header_size + ranges_size:
            warning(
                'Warning: truncated DIAG_LOG_CONFIG_F range payload: got %d bytes (minimum %d)'
                % (len(payload), header_size + ranges_size)
            )
            return False

        log_masks = unpack_from('<16I', payload, header_size)

        self._log_type_to_mask_bitsize = {
            log_type: log_mask_bitsize
            for log_type, log_mask_bitsize in enumerate(log_masks)
            if log_mask_bitsize
        }
        return True

    def _compute_desired_log_masks(self, log_modules):

        desired_masks = {}

        if not log_modules:
            for log_type, num_bits in self._log_type_to_mask_bitsize.items():
                desired_masks[log_type] = build_log_mask(
                    log_type, num_bits, allowed_codes=None, bit_value=0
                )
            return desired_masks

        unrestricted = any(
            getattr(module, 'limit_registered_logs', None) is None
            for module in log_modules
        )

        if unrestricted:
            allowed_codes = None
        else:
            allowed_codes = set()
            for module in log_modules:
                allowed_codes.update(module.limit_registered_logs)

        for log_type, num_bits in self._log_type_to_mask_bitsize.items():
            desired_masks[log_type] = build_log_mask(
                log_type, num_bits, allowed_codes=allowed_codes, bit_value=1
            )

        return desired_masks

    def _sync_log_masks(self):

        if not hasattr(self, 'send_request'):
            return

        with self.log_mask_lock:
            with self.modules_lock:
                log_modules = [
                    module
                    for module in self.modules
                    if isinstance(module, EnableLogMixin)
                ]

            if self._log_type_to_mask_bitsize is None:
                if not log_modules:
                    return
                if not self._retrieve_log_id_ranges():
                    return

            desired_masks = self._compute_desired_log_masks(log_modules)

            header_spec = '<3xII'
            header_size = calcsize(header_spec)
            equip_header_spec = '<3xIII'
            equip_header_size = calcsize(equip_header_spec)
            enabled_log_types = []

            for log_type, num_bits in self._log_type_to_mask_bitsize.items():
                desired_mask = desired_masks[log_type]
                if self._active_log_masks.get(log_type) == desired_mask:
                    continue

                if (
                    self._logs_disabled_baseline
                    and log_type not in self._active_log_masks
                    and not any(desired_mask)
                ):
                    self._active_log_masks[log_type] = desired_mask
                    continue

                def _match_set_mask_reply(
                    reply_opcode, reply_payload, expected_log_type=log_type
                ):
                    if (
                        reply_opcode == DIAG_LOG_CONFIG_F
                        and len(reply_payload) >= equip_header_size
                    ):
                        reply_op, _reply_status, reply_equip_id = unpack_from(
                            equip_header_spec, reply_payload
                        )
                        if (
                            reply_op == LOG_CONFIG_SET_MASK_OP
                            and reply_equip_id != expected_log_type
                        ):
                            return False
                    return True

                opcode, payload = self.send_recv(
                    DIAG_LOG_CONFIG_F,
                    pack(
                        '<3xIII',
                        LOG_CONFIG_SET_MASK_OP,
                        log_type,
                        num_bits,
                    )
                    + desired_mask,
                    accept_error=True,
                    response_matcher=_match_set_mask_reply,
                )

                if opcode != DIAG_LOG_CONFIG_F:
                    warning(
                        'Warning: log set-mask for equipment ID %d returned %s (expected DIAG_LOG_CONFIG_F)'
                        % (log_type, message_id_to_name.get(opcode, opcode))
                    )
                    continue

                if len(payload) < header_size:
                    warning(
                        'Warning: truncated DIAG_LOG_CONFIG_F set-mask reply for equipment ID %d: got %d bytes (minimum %d)'
                        % (log_type, len(payload), header_size)
                    )
                    continue

                operation, status = unpack_from(header_spec, payload)

                if operation != LOG_CONFIG_SET_MASK_OP:
                    warning(
                        'Warning: unexpected DIAG_LOG_CONFIG_F set-mask operation %d (expected %d) for equipment ID %d'
                        % (operation, LOG_CONFIG_SET_MASK_OP, log_type)
                    )
                    continue

                if status != LOG_CONFIG_SUCCESS_S:
                    warning(
                        'Warning: log operation %d for equipment ID %d resulted in status %d'
                        % (operation, log_type, status)
                    )
                    continue

                if len(payload) >= equip_header_size:
                    (reply_equip_id,) = unpack_from('<I', payload, header_size)
                    if reply_equip_id != log_type:
                        warning(
                            'Warning: unexpected DIAG_LOG_CONFIG_F set-mask equipment ID %d (expected %d)'
                            % (reply_equip_id, log_type)
                        )
                        continue

                self._active_log_masks[log_type] = desired_mask

                if log_modules and any(desired_mask):
                    enabled_log_types.append(
                        '%s (%d)'
                        % (LOG_TYPE_NAMES.get(log_type, 'UNKNOWN'), log_type)
                    )

            if enabled_log_types:
                info('Enabled logging for: ' + ', '.join(enabled_log_types))

    def _sync_log_masks_async(self):

        try:
            self._sync_log_masks()

        except Exception:
            error(format_exc())

        finally:
            with self.modules_lock:
                no_modules = not self.modules
            if no_modules:
                with self.shutdown_event:
                    self.shutdown_event.notify()

    """
        This function will send a message on the diag socket, and wait for
        the main thread to wake it up when the corresponding response is
        received, for returning it.
        
        :param req_opcode: first byte of the unframed Diag message to send (int).
        :param req_payload: subsequent bytes (bytes).
        :param accept_error: Whether an error response is acceptable
        
        :returns An (resp_opcode, resp_payload) tuple of the response.
    """

    def send_recv(
        self, req_opcode, req_payload, accept_error=False, response_matcher=None
    ):

        with self.input_send_lock:
            with self.event_diag_response_received:
                self.raw_diag_response = None
                self._response_ready = False
                self._pending_req_opcode = req_opcode
                self._pending_response_matcher = response_matcher

                raw_response = None
                try:
                    for nb_tries in range(self.DIAG_MAX_RETRANSMITS + 1):
                        self.send_request(
                            req_opcode, req_payload
                        )  # Dispatched to the underlying input

                        deadline = monotonic() + self.DIAG_TIMEOUT
                        while not self._response_ready:
                            remaining = deadline - monotonic()
                            if remaining <= 0:
                                break
                            self.event_diag_response_received.wait(remaining)

                        if self._response_ready:
                            raw_response = self.raw_diag_response
                            break
                finally:
                    self.raw_diag_response = None
                    self._response_ready = False
                    self._pending_req_opcode = None
                    self._pending_response_matcher = None

                if raw_response is None:
                    error(
                        'Error: Diag request %s with payload %s timed out'
                        % (
                            message_id_to_name.get(req_opcode, req_opcode),
                            repr(req_payload),
                        )
                    )

                    with self.shutdown_event:
                        self.shutdown_event.notify()

                    exit()

                resp_opcode, resp_payload = (
                    raw_response[0],
                    raw_response[1:],
                )

                if resp_opcode not in (req_opcode, *DIAG_OPCODE_ERRORS):
                    error(
                        (
                            'Error: unmatched response received: %s with payload %s, while '
                            + 'the request was %s with payload %s. This is possibly due to '
                            + 'another client talking to the Diag device (which is forbidden).'
                        )
                        % (
                            message_id_to_name.get(resp_opcode, resp_opcode),
                            repr(resp_payload),
                            message_id_to_name.get(req_opcode, req_opcode),
                            repr(req_payload),
                        )
                    )

                    with self.shutdown_event:
                        self.shutdown_event.notify()

                    exit()

                if resp_opcode in DIAG_OPCODE_ERRORS and not accept_error:
                    error(
                        (
                            'Error: error response received: %s with payload %s, while '
                            + 'the request was %s with payload %s. Maybe this operation is '
                            + 'not supported by your device.'
                        )
                        % (
                            message_id_to_name.get(resp_opcode, resp_opcode),
                            repr(resp_payload),
                            message_id_to_name.get(req_opcode, req_opcode),
                            repr(req_payload),
                        )
                    )

                    with self.shutdown_event:
                        self.shutdown_event.notify()

                    exit()

                return resp_opcode, resp_payload

    """
        This function will call the "on_message" and "on_log" function for
        each of the current modules, when a response, message or log is
        received
    """

    def dispatch_received_diag_packet(self, unframed_diag_packet):

        opcode, payload = unframed_diag_packet[0], unframed_diag_packet[1:]

        if opcode == DIAG_LOG_F:  # This is a raw "log" structure
            # It is made of an outer header and an inner header. When logs are
            # saved using the DLF format, generated by QXDM, only the inner
            # header is saved.

            outer_hdr_size = calcsize('<BH')
            inner_hdr_size = calcsize('<HHQ')
            if len(payload) < outer_hdr_size + inner_hdr_size:
                warning(
                    'Dismissing truncated DIAG_LOG_F packet of payload size %d (minimum %d)'
                    % (len(payload), outer_hdr_size + inner_hdr_size)
                )
                return

            (pending_msgs, log_outer_length), inner_log_packet = (
                unpack_from('<BH', payload),
                payload[outer_hdr_size:],
            )

            log_inner_length, log_type, log_time = unpack_from(
                '<HHQ', inner_log_packet
            )

            if log_inner_length < inner_hdr_size:
                warning(
                    'Dismissing DIAG_LOG_F log type 0x%04x with invalid inner length %d (< %d)'
                    % (log_type, log_inner_length, inner_hdr_size)
                )
                return

            if len(inner_log_packet) < log_inner_length:
                warning(
                    'Dismissing truncated DIAG_LOG_F log type 0x%04x: inner length %d exceeds available %d bytes'
                    % (log_type, log_inner_length, len(inner_log_packet))
                )
                return

            log_header = inner_log_packet[:inner_hdr_size]
            log_payload = inner_log_packet[inner_hdr_size:log_inner_length]

            # Call the function that will dispatch the log packet, along with
            # metadata (log type, original inner header, timestamp)

            # For the timestamp, we're passing the current timestamp of the
            # host machine, as we're here because we received the packet live,
            # and we can't always reliably decode the timestamp contained in
            # the log header which may use a handful of different formats.

            self.dispatch_diag_log(
                log_type,  # 16-bit log code
                log_payload,  # Inner log payload
                log_header,  # Inner log header
                time(),  # Timestamp
            )

        elif opcode == DIAG_MULTI_RADIO_CMD_F:
            # See https://github.com/fgsect/scat/blob/f1538b3/parsers/qualcomm/qualcommparser.py#L331

            self.dispatch_received_diag_packet(payload[7:])

        elif opcode in (
            DIAG_MSG_F,
            DIAG_EXT_MSG_F,
            DIAG_EXT_MSG_TERSE_F,
            DIAG_QSR_EXT_MSG_TERSE_F,
            DIAG_QSR4_EXT_MSG_TERSE_F,
        ):  # This is a "message" string
            self.dispatch_diag_message(opcode, payload)

        else:  # This is a "response"
            self.dispatch_diag_response(unframed_diag_packet)

    def dispatch_diag_response(self, unframed_diag_packet):

        if not unframed_diag_packet:
            return

        opcode, payload = unframed_diag_packet[0], unframed_diag_packet[1:]

        debug(
            '[<] Received response %s of length %d: %s'
            % (
                message_id_to_name.get(opcode, opcode),
                len(payload),
                repr(payload),
            )
        )

        with self.event_diag_response_received:
            if self._pending_req_opcode is None:
                warning(
                    'Dropping unsolicited or late Diag response %s of length %d'
                    % (message_id_to_name.get(opcode, opcode), len(payload))
                )
                return

            if self._response_ready:
                warning(
                    'Dropping duplicate Diag response %s of length %d while previous response is pending'
                    % (message_id_to_name.get(opcode, opcode), len(payload))
                )
                return

            if opcode not in (self._pending_req_opcode, *DIAG_OPCODE_ERRORS):
                warning(
                    'Dropping mismatched Diag response %s (expected %s)'
                    % (
                        message_id_to_name.get(opcode, opcode),
                        message_id_to_name.get(
                            self._pending_req_opcode, self._pending_req_opcode
                        ),
                    )
                )
                return

            if (
                opcode == self._pending_req_opcode
                and self._pending_response_matcher is not None
                and not self._pending_response_matcher(opcode, payload)
            ):
                warning(
                    'Dropping stale or mismatched Diag response %s rejected by response matcher'
                    % message_id_to_name.get(opcode, opcode)
                )
                return

            self.raw_diag_response = unframed_diag_packet
            self._response_ready = True

            self.event_diag_response_received.notify_all()

    def dispatch_diag_log(self, log_type, log_payload, log_header, timestamp):

        debug(
            '[<] Received log 0x%04x of length %d: %s'
            % (log_type, len(log_payload), repr(log_payload))
        )

        with self._dispatch_lock:
            with self.modules_lock:
                modules_snapshot = list(self.modules)

            for module in modules_snapshot:
                if hasattr(module, 'on_log'):
                    try:
                        module.on_log(
                            log_type, log_payload, log_header, timestamp
                        )
                    except Exception as exc:
                        error(
                            'Exception in %s.on_log (log 0x%04x): %s: %s'
                            % (
                                type(module).__name__,
                                log_type,
                                type(exc).__name__,
                                exc,
                            )
                        )
                        debug(format_exc())

    def dispatch_diag_message(self, opcode, payload):

        debug(
            '[<] Received message with opcode %s of length %d: %s'
            % (
                message_id_to_name.get(opcode, opcode),
                len(payload),
                repr(payload),
            )
        )

        with self.modules_lock:
            modules_snapshot = list(self.modules)

        for module in modules_snapshot:
            if hasattr(module, 'on_message'):
                module.on_message(opcode, payload)

    """
        remove_module: Remove a module from self.modules. If the current input
        allows to send diag messages to a device, call "on_deinit" for this
        module and recompute the unioned log masks. In all cases, call
        "__del__" for this module.
    """

    def remove_module(self, module):

        removed = False
        is_log_module = isinstance(module, EnableLogMixin)
        deferred_sync = False

        try:
            with self.deinitialization_lock:
                with self.modules_lock:
                    if module in self.modules:
                        self.modules.remove(module)
                        removed = True

                if removed:
                    try:
                        if hasattr(module, 'on_deinit') and hasattr(
                            self, 'send_request'
                        ):
                            module.on_deinit()

                    except Exception:
                        error(format_exc())

                    finally:
                        self._close_module(module)

            if (
                removed
                and is_log_module
                and hasattr(self, 'send_request')
                and self.modules_already_initialized
            ):
                if current_thread().ident == self._read_thread_ident:
                    deferred_sync = True
                    Thread(
                        target=self._sync_log_masks_async, daemon=True
                    ).start()
                else:
                    self._sync_log_masks()

        finally:
            # When all modules have been removed and deinitialized successfully,
            # interrupt the main thread.

            if not deferred_sync:
                with self.modules_lock:
                    no_modules = not self.modules
                if no_modules:
                    with self.shutdown_event:
                        self.shutdown_event.notify()

    @staticmethod
    def _close_module(module):
        if hasattr(module, 'close'):
            try:
                module.close()
            except Exception:
                error(format_exc())
        elif hasattr(module, '__del__'):
            try:
                module.__del__()
            except Exception:
                error(format_exc())

    def _flush_and_close_modules(self):
        with self.modules_lock:
            modules_snapshot = list(self.modules)

        for module in modules_snapshot:
            if hasattr(module, 'close'):
                try:
                    module.close()
                except Exception:
                    error(format_exc())

    def _finalize_modules_locally(self):
        with self.deinitialization_lock:
            with self.modules_lock:
                modules_snapshot = list(self.modules)
                self.modules.clear()

            for module in modules_snapshot:
                self._close_module(module)

    """
        _deinit_modules: detach and deinitialize all remaining modules, then
        clear active DIAG log masks in a single batched pass.
    """

    def _deinit_modules(self):
        removed_log_module = False

        try:
            with self.deinitialization_lock:
                with self.modules_lock:
                    modules_snapshot = list(self.modules)
                    self.modules.clear()

                for module in modules_snapshot:
                    if isinstance(module, EnableLogMixin):
                        removed_log_module = True
                    try:
                        if hasattr(module, 'on_deinit') and hasattr(
                            self, 'send_request'
                        ):
                            module.on_deinit()
                    except Exception:
                        error(format_exc())
                    finally:
                        self._close_module(module)

            if (
                removed_log_module
                and hasattr(self, 'send_request')
                and self.modules_already_initialized
            ):
                self._sync_log_masks()
        except Exception:
            error(format_exc())
        finally:
            with self.shutdown_event:
                self.shutdown_event.notify()

    def dispose(self, disposing=True):
        """
        Release unmanaged ressources
        """
        pass

    def __del__(self):
        self.dispose(disposing=False)


from ..protocol import messages

message_id_to_name = {
    value: key
    for key, value in messages.__dict__.items()
    if key.startswith('DIAG_')
}

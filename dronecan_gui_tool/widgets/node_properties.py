#
# Copyright (C) 2016  UAVCAN Development Team  <uavcan.org>
#
# This software is distributed under the terms of the MIT License.
#
# Author: Pavel Kirienko <pavel.kirienko@zubax.com>
#

import dronecan
import os
import datetime
from collections import OrderedDict, deque, namedtuple
from functools import partial
from PyQt6.QtWidgets import QDialog, QGridLayout, QLabel, QLineEdit, QGroupBox, QVBoxLayout, QHBoxLayout, QStatusBar,\
    QHeaderView, QSpinBox, QCheckBox, QFileDialog, QApplication, QPlainTextEdit
from PyQt6.QtCore import QTimer, Qt
from PyQt6.QtGui import QPalette
from logging import getLogger
from . import get_monospace_font, make_icon_button, BasicTable, show_error, request_confirmation
from .node_monitor import node_health_to_color, node_mode_to_color
from .file_server import FileServer_PathKey
from ..am32_rtttl import AM32_Rtttl
from ..paths import normalize_local_path


logger = getLogger(__name__)


REQUEST_PRIORITY = 30

PARAM_FETCH_PIPELINE_DEPTH = 5
PARAM_FETCH_MAX_RETRIES = 5
PARAM_FETCH_RETRY_DELAY = 0.1

# Loading a parameter file sends one GetSet request per changed parameter. Requests are paced by
# responses: a new request goes out only when an earlier one has been answered or has given up,
# so at most PARAM_LOAD_PIPELINE_DEPTH requests are outstanding on the bus at any time.
PARAM_LOAD_PIPELINE_DEPTH = 1
PARAM_LOAD_MAX_RETRIES = 3
PARAM_LOAD_RETRY_DELAY = 0.1
# Stop the load if this many params in a row time out after all their retries.
PARAM_LOAD_MAX_CONSECUTIVE_TIMEOUTS = 3


ParamChange = namedtuple('ParamChange', 'index name value')


def make_param_value(value_type, str_value):
    '''Build a param.Value of the given union field type from its string form.'''
    if value_type == 'integer_value':
        return dronecan.uavcan.protocol.param.Value(integer_value=int(str_value))
    if value_type == 'real_value':
        return dronecan.uavcan.protocol.param.Value(real_value=float(str_value))
    if value_type == 'boolean_value':
        return dronecan.uavcan.protocol.param.Value(
            boolean_value=str_value.lower() in ['true', '1', 't', 'y', 'yes'])
    if value_type == 'string_value':
        return dronecan.uavcan.protocol.param.Value(string_value=str_value)
    raise ValueError('unsupported parameter type %r' % value_type)


def param_values_equal(a, b):
    '''True if two param.Value unions hold the same type and value.'''
    a_type = dronecan.get_active_union_field(a)
    if a_type != dronecan.get_active_union_field(b):
        return False
    if a_type == 'empty':
        return True
    a_value, b_value = getattr(a, a_type), getattr(b, a_type)
    if a_type == 'string_value':
        return bytes(a_value) == bytes(b_value)
    return a_value == b_value


def _describe_unknown_names(names, limit=5):
    '''Status text for names in a param file that the node does not have, or '' if there are none.'''
    if not names:
        return ''
    shown = ', '.join(names[:limit]) + (', ...' if len(names) > limit else '')
    return '%d name%s in the file not on the node (%s)' % (len(names), '' if len(names) == 1 else 's', shown)


def build_param_load_changes(lines, params):
    '''Compare the lines of a parameter file with the fetched parameters.

    `params` must be the fetched parameter list, where params[i] is the parameter at index i.
    Returns (changes, unknown_names): a ParamChange for each parameter whose value in the file differs
    from the node's value, in file order, and the names in the file that the node does not have.
    Raises ValueError if a line cannot be parsed, so that nothing is sent for a bad file.
    '''
    by_name = {str(p.name): (index, p) for index, p in enumerate(params)}
    changes = OrderedDict()
    unknown_names = []
    for line_no, line in enumerate(lines, 1):
        fields = line.split()
        if not fields:
            continue
        if len(fields) < 2:
            raise ValueError('line %d: expected "<name> <value>", got %r' % (line_no, line.strip()))
        name, str_value = fields[0], fields[1]
        if name not in by_name:
            unknown_names.append(name)
            continue
        index, param = by_name[name]
        try:
            if AM32_Rtttl.is_am32_melody_param_from_file(name):
                melody = AM32_Rtttl.to_am32_startup_melody(str_value, 128)['data']
                value = dronecan.uavcan.protocol.param.Value(string_value=melody)
            else:
                value = make_param_value(dronecan.get_active_union_field(param.value), str_value)
        except Exception as ex:
            raise ValueError('line %d (%s): %s' % (line_no, name, ex)) from ex
        if param_values_equal(value, param.value):
            changes.pop(index, None)
            continue
        changes[index] = ParamChange(index, name, value)
    return list(changes.values()), unknown_names


class FieldValueWidget(QLineEdit):
    def __init__(self, parent, initial_value=None):
        super(FieldValueWidget, self).__init__(parent)
        self.setFont(get_monospace_font())
        self.setReadOnly(True)
        if initial_value is None:
            self.setEnabled(False)
        else:
            self.setText(str(initial_value))

    def disable(self):
        self.setEnabled(False)

    def set(self, value):
        if not self.isEnabled():
            self.setEnabled(True)
        value = str(value)
        if self.text() != value:
            self.setText(value)

    def clear(self):
        if not self.isEnabled():
            self.setEnabled(True)
        super(FieldValueWidget, self).clear()

    def set_background_color(self, color):
        if color is None:
            color = QApplication.palette().color(QPalette.Base)
        palette = QPalette()
        palette.setColor(QPalette.Base, color)
        self.setPalette(palette)


class InfoBox(QGroupBox):
    def __init__(self, parent, target_node_id, node_monitor):
        super(InfoBox, self).__init__(parent)
        self.setTitle('Node info')

        self._target_node_id = target_node_id
        self._node_monitor = node_monitor

        self._update_timer = QTimer(self)
        self._update_timer.timeout.connect(self._update)
        self._update_timer.setSingleShot(False)
        self._update_timer.start(1000)

        layout = QGridLayout(self)

        def make_field(name, field_stretch_ratios=None):
            row = layout.rowCount()
            layout.addWidget(QLabel(name, self), row, 0)
            if not field_stretch_ratios:
                field = FieldValueWidget(self)
                layout.addWidget(field, row, 1)
                return field
            else:
                fields = [FieldValueWidget(self) for _ in field_stretch_ratios]
                hbox = QHBoxLayout(self)
                hbox.setContentsMargins(0, 0, 0, 0)
                for f, stretch_ratio in zip(fields, field_stretch_ratios):
                    hbox.addWidget(f, stretch_ratio)
                layout.addLayout(hbox, row, 1)
                return fields

        self._node_id_name = make_field('Node ID / Name', field_stretch_ratios=(1, 8))
        self._node_id_name[0].set(target_node_id)

        self._mode_health_uptime = make_field('Mode / Health / Uptime', field_stretch_ratios=(1, 1, 1))
        self._vendor_status = make_field('Vendor-specific code', field_stretch_ratios=(1, 1, 2))

        self._sw_version_crc = make_field('Software version/CRC64', field_stretch_ratios=(1, 1))
        self._hw_version_uid = make_field('Hardware version/UID', field_stretch_ratios=(1, 6))
        self._cert_of_auth = make_field('Cert. of authenticity')

        self.setLayout(layout)

        self._update()

    def _update(self):
        logger.debug('Update...')

        # noinspection PyBroadException
        try:
            entry = self._node_monitor.get(self._target_node_id)
        except Exception:
            self.setEnabled(False)
            return

        self.setEnabled(True)

        if entry.status:        # Status should be always available...
            self._mode_health_uptime[0].set(dronecan.value_to_constant_name(entry.status, 'mode', keep_literal=True))
            self._mode_health_uptime[1].set(dronecan.value_to_constant_name(entry.status, 'health', keep_literal=True))
            self._mode_health_uptime[2].set(datetime.timedelta(days=0, seconds=entry.status.uptime_sec))

            self._mode_health_uptime[0].set_background_color(node_mode_to_color(entry.status.mode))
            self._mode_health_uptime[1].set_background_color(node_health_to_color(entry.status.health))

            vssc = entry.status.vendor_specific_status_code
            self._vendor_status[0].set(vssc)
            self._vendor_status[1].set('0x%04x' % vssc)
            self._vendor_status[2].set('0b' + bin((vssc >> 8) & 0xFF)[2:].zfill(8) +
                                       '_' + bin(vssc & 0xFF)[2:].zfill(8))

        if entry.info:
            inf = entry.info
            self._node_id_name[1].set(inf.name.decode())

            swver = '%d.%d' % (inf.software_version.major, inf.software_version.minor)
            if inf.software_version.optional_field_flags & inf.software_version.OPTIONAL_FIELD_FLAG_VCS_COMMIT:
                swver += '.%08x' % inf.software_version.vcs_commit
            self._sw_version_crc[0].set(swver)

            if inf.software_version.optional_field_flags & inf.software_version.OPTIONAL_FIELD_FLAG_IMAGE_CRC:
                self._sw_version_crc[1].set('0x%016x' % inf.software_version.image_crc)
            else:
                self._sw_version_crc[1].clear()

            self._hw_version_uid[0].set('%d.%d' % (inf.hardware_version.major, inf.hardware_version.minor))

            if not all([x == 0 for x in inf.hardware_version.unique_id]):
                self._hw_version_uid[1].set(' '.join(['%02x' % x for x in inf.hardware_version.unique_id]))
            else:
                self._hw_version_uid[1].clear()

            if len(inf.hardware_version.certificate_of_authenticity):
                self._cert_of_auth.set(' '.join(['%02x' % x for x in inf.hardware_version.certificate_of_authenticity]))
            else:
                self._cert_of_auth.clear()
        else:
            self._node_id_name[1].disable()
            self._sw_version_crc[0].disable()
            self._sw_version_crc[1].disable()
            self._hw_version_uid[0].disable()
            self._hw_version_uid[1].disable()
            self._cert_of_auth.disable()


class Controls(QGroupBox):
    def __init__(self, parent, node, target_node_id, file_server_widget, dynamic_node_id_allocator_widget):
        super(Controls, self).__init__(parent)
        self.setTitle('Node controls')

        self._node = node
        self._target_node_id = target_node_id
        self._file_server_widget = file_server_widget
        self._dynamic_node_id_allocator_widget = dynamic_node_id_allocator_widget

        self._restart_button = make_icon_button('fa6s.power-off', 'Restart the node [dronecan.uavcan.protocol.RestartNode]', self,
                                                text='Restart', on_clicked=self._do_restart)

        self._transport_stats_button = make_icon_button('fa6s.truck',
                                                        'Request transport stats [dronecan.uavcan.protocol.GetTransportStats]',
                                                        self, text='Get Transport Stats',
                                                        on_clicked=self._do_get_transport_stats)

        self._update_button = make_icon_button('fa6s.bug',
                                               'Request firmware update [dronecan.uavcan.protocol.file.BeginFirmwareUpdate]',
                                               self, text='Update Firmware', on_clicked=self._do_firmware_update)

        layout = QHBoxLayout(self)
        layout.addWidget(self._restart_button, 1)
        layout.addWidget(self._transport_stats_button, 1)
        layout.addWidget(self._update_button, 1)
        self.setLayout(layout)

    def _do_restart(self):
        request = dronecan.uavcan.protocol.RestartNode.Request(magic_number=dronecan.uavcan.protocol.RestartNode.Request().MAGIC_NUMBER)
        if not request_confirmation('Confirm node restart',
                                    'Do you really want to send request dronecan.uavcan.protocol.RestartNode?', self):
            return

        def callback(e):
            if e is None:
                self.window().show_message('Restart request timed out')
            else:
                self.window().show_message('Restart request response: %s', e.response)

        try:
            self._node.request(request, self._target_node_id, callback, priority=REQUEST_PRIORITY)
            self.window().show_message('Restart requested')
        except Exception as ex:
            show_error('Node error', 'Could not send restart request', ex, self)

    def _do_get_transport_stats(self):
        def callback(e):
            if e is None:
                self.window().show_message('Transport stats request timed out')
            else:
                text = dronecan.to_yaml(e.response)
                win = QDialog(self)
                view = QPlainTextEdit(win)
                view.setReadOnly(True)
                view.setFont(get_monospace_font())
                view.setPlainText(text)
                view.setLineWrapMode(QPlainTextEdit.NoWrap)
                layout = QVBoxLayout(win)
                layout.addWidget(view)
                win.setModal(True)
                win.setWindowTitle('Transport stats of node %r' % e.transfer.source_node_id)
                win.setLayout(layout)
                win.show()
        try:
            self._node.request(dronecan.uavcan.protocol.GetTransportStats.Request(),
                               self._target_node_id, callback, priority=REQUEST_PRIORITY)
            self.window().show_message('Transport stats requested')
        except Exception as ex:
            show_error('Node error', 'Could not send stats request', ex, self)


    def _do_firmware_update(self):
        # Making sure the node is not anonymous
        if self._node.is_anonymous:
            show_error('Cannot request firmware update', 'Local node is anonymous',
                       'Assign a node ID to the local node in order to issue requests (see the main window)', self)
            return

        # Requesting the firmware path
        fw_file = QFileDialog().getOpenFileName(self, 'Select firmware file', '',
                                                'Binary images (*.bin);;ArduPilot Firmware (*.apj);;AM32 Firmware (*.amj);;PX4 Firmware (*.px4);;Hex (*.hex);;All files (*.*)')
        if not fw_file[0]:
            self.window().show_message('Cancelled')
            return
        fw_file = normalize_local_path(fw_file[0])

        # Making sure the file is readable by the process
        try:
            with open(fw_file, 'rb') as f:
                f.read(100)
        except Exception as ex:
            show_error('Bad file', 'Specified firmware file is not readable', ex, self)
            return

        # Configuring the file server
        try:
            self.window().show_message('Configuring the file server...')
            self._file_server_widget.add_path(fw_file)
            self._file_server_widget.force_start()
        except Exception as ex:
            show_error('File server error', 'Could not configure the file server', ex, self)
            return

        remote_fw_file = FileServer_PathKey(fw_file)
        logger.info('Firmware file remote path: %r', remote_fw_file)

        deferred_request_handle = None
        node_status_handle = None
        num_remaining_requests = 4

        def on_success_or_timeout():
            nonlocal deferred_request_handle
            nonlocal node_status_handle

            if deferred_request_handle is not None:
                deferred_request_handle.remove()
                deferred_request_handle = None
            if node_status_handle is not None:
                node_status_handle.remove()
                node_status_handle = None

        # Sending update requests
        def on_response(e):
            nonlocal deferred_request_handle

            assert deferred_request_handle is None

            deferred_request_handle = self._node.defer(2, send_request)

            if e is None:
                self.window().show_message('One of firmware update requests has timed out')
            else:
                logger.info('Firmware update response: %s', e.response)
                self.window().show_message('Firmware update response: %s', e.response)

                if e.response.error == e.response.ERROR_IN_PROGRESS:
                    on_success_or_timeout()

        def on_node_status(e):
            if e.transfer.source_node_id == self._target_node_id and e.message.mode == e.message.MODE_SOFTWARE_UPDATE \
            and e.message.health < e.message.HEALTH_ERROR:
                on_success_or_timeout()

        def send_request():
            nonlocal num_remaining_requests
            nonlocal deferred_request_handle

            deferred_request_handle = None

            if num_remaining_requests > 0:
                num_remaining_requests -= 1
                request = dronecan.uavcan.protocol.file.BeginFirmwareUpdate.Request(
                    source_node_id=self._node.node_id,
                    image_file_remote_path=dronecan.uavcan.protocol.file.Path(path=remote_fw_file))
                self.window().show_message('Sending request (%d to go) %s', num_remaining_requests, request)
                try:
                    self._node.request(request, self._target_node_id, on_response, priority=REQUEST_PRIORITY)
                except Exception as ex:
                    show_error('Firmware update error', 'Could not send firmware update request', ex, self)
            else:
                on_success_or_timeout()

        node_status_handle = self._node.add_handler(dronecan.uavcan.protocol.NodeStatus, on_node_status)
        send_request()  # Kickstarting the process, it will continue in the background


def get_union_value(u):
    return getattr(u, dronecan.get_active_union_field(u))


def round_float(x):
    return round(x, 9)


def render_union(u, is_melody=False):
    value = get_union_value(u)
    if 'boolean' in dronecan.get_active_union_field(u):
        return bool(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return round_float(value)
    if isinstance(value, dronecan.transport.ArrayValue):
        if is_melody:
            melody_string = 'Valid!'
            try:
                melody_string = AM32_Rtttl.get_melody_string_from_dronecan_param_value(value)
            except:
                logger.error('Valid melody String')
            return melody_string
        else:
            return value
    if 'uavcan.protocol.param.Empty' in str(value):
        return ''
    return value


class ConfigParamEditWindow(QDialog):
    def __init__(self, parent, node, target_node_id, param_struct, update_callback):
        super(ConfigParamEditWindow, self).__init__(parent)
        self.setWindowTitle('Edit configuration parameter')
        self.setModal(True)

        self._node = node
        self._target_node_id = target_node_id
        self._param_struct = param_struct
        self._update_callback = update_callback

        self._is_tune_editor = AM32_Rtttl.is_am32_melody_param(param_struct)

        min_val = get_union_value(param_struct.min_value)
        if 'uavcan.protocol.param.Empty' in str(min_val):
            min_val = None

        max_val = get_union_value(param_struct.max_value)
        if 'uavcan.protocol.param.Empty' in str(max_val):
            max_val = None

        value = get_union_value(param_struct.value)
        self._value_widget = None
        value_type = dronecan.get_active_union_field(param_struct.value)

        if value_type == 'integer_value':
            min_val = min_val if min_val is not None else -0x8000000000000000
            max_val = max_val if max_val is not None else 0x7FFFFFFFFFFFFFFF
            if min_val >= -0x80000000 and \
               max_val <= +0x7FFFFFFF:
                self._value_widget = QSpinBox(self)
                self._value_widget.setMaximum(int(max_val))
                self._value_widget.setMinimum(int(min_val))
                self._value_widget.setValue(value)
        if value_type == 'real_value':
            min_val = round_float(min_val) if min_val is not None else -3.4028235e+38
            max_val = round_float(max_val) if max_val is not None else 3.4028235e+38
            value = round_float(value)
        if value_type == 'boolean_value':
            self._value_widget = QCheckBox(self)
            self._value_widget.setChecked(bool(value))

        if value_type == 'string_value':
            if isinstance(value, dronecan.transport.ArrayValue):
                self._value_widget = QPlainTextEdit(self)
                self._value_widget.setFixedSize(500, 100)
                if AM32_Rtttl.is_am32_melody_param(param_struct):
                    melody_string = "Valid!"
                    try:
                        melody_string = AM32_Rtttl.get_melody_string_from_dronecan_param_value(value)
                    except:
                        logger.error('Valid melody String')
                    self._value_widget.setPlainText(melody_string)
                else:
                    self._value_widget = QLineEdit(self)
                    self._value_widget.setText(str(value))

        if self._value_widget is None:
            self._value_widget = QLineEdit(self)
            self._value_widget.setText(str(value))
        self._value_widget.setFont(get_monospace_font())

        layout = QGridLayout(self)

        def add_const_field(label, *values):
            row = layout.rowCount()
            layout.addWidget(QLabel(label, self), row, 0)
            if len(values) == 1:
                layout.addWidget(FieldValueWidget(self, values[0]), row, 1)
            else:
                sub_layout = QHBoxLayout(self)
                for idx, v in enumerate(values):
                    sub_layout.addWidget(FieldValueWidget(self, v))
                layout.addLayout(sub_layout, row, 1)

        add_const_field('Name', param_struct.name)
        if not self._is_tune_editor:
            add_const_field('Type', dronecan.get_active_union_field(param_struct.value).replace('_value', ''))
            add_const_field('Min/Max', min_val, max_val)
            add_const_field('Default', render_union(param_struct.default_value))
            layout.addWidget(QLabel('Value', self), layout.rowCount(), 0)
            layout.addWidget(self._value_widget, layout.rowCount() - 1, 1)
        else:
            layout.addWidget(QLabel('Melody', self), layout.rowCount(), 0)
            layout.addWidget(self._value_widget, layout.rowCount() - 1, 1)

        fetch_button = make_icon_button('fa6s.arrows-rotate', 'Read parameter from the node', self, text='Fetch',
                                        on_clicked=self._do_fetch)
        set_default_button = make_icon_button('fa6s.fire-extinguisher', 'Restore default value', self, text='Restore',
                                              on_clicked=self._restore_default)
        send_button = make_icon_button('fa6s.bolt', 'Send parameter to the node', self, text='Send',
                                       on_clicked=self._do_send)
        cancel_button = make_icon_button('fa6s.xmark', 'Close this window; unsent changes will be lost', self,
                                         text='Cancel', on_clicked=self.close)

        controls_layout = QGridLayout(self)
        controls_layout.addWidget(fetch_button, 0, 0)
        controls_layout.addWidget(send_button, 0, 1)
        controls_layout.addWidget(set_default_button, 1, 0)
        controls_layout.addWidget(cancel_button, 1, 1)
        layout.addLayout(controls_layout, layout.rowCount(), 0, 1, 2)

        self._status_bar = QStatusBar(self)
        self._status_bar.setSizeGripEnabled(False)
        layout.addWidget(self._status_bar, layout.rowCount(), 0, 1, 2)

        left, top, right, bottom = layout.getContentsMargins()
        bottom = 0
        layout.setContentsMargins(left, top, right, bottom)

        self.setLayout(layout)

    def show_message(self, text, *fmt):
        self._status_bar.showMessage(text % fmt)

    def _assign(self, value_union):
        value = get_union_value(value_union)

        if dronecan.get_active_union_field(value_union) == 'real_value':
            value = round_float(value)

        if hasattr(self._value_widget, 'setValue'):
            self._value_widget.setValue(value)
            self._update_callback(value)
        elif hasattr(self._value_widget, 'setChecked'):
            self._value_widget.setChecked(bool(value))
            self._update_callback(bool(value))
        else:
            if self._is_tune_editor:
                melody_string = AM32_Rtttl.get_melody_string_from_dronecan_param_value(value)
                str_value = melody_string
            else:
                str_value = str(value)
            if type(self._value_widget) == QPlainTextEdit:
                self._value_widget.setPlainText(str_value)
            else:
                self._value_widget.setText(str_value)
            self._update_callback(value, self._is_tune_editor)

    def _on_response(self, e):
        if e is None:
            self.show_message('Request timed out')
        else:
            logger.info('Param get/set response: %s', e.response)
            self._assign(e.response.value)
            self.show_message('Response received')

    def _restore_default(self):
        self._assign(self._param_struct.default_value)

    def _do_fetch(self):
        try:
            request = dronecan.uavcan.protocol.param.GetSet.Request(name=self._param_struct.name)
            self._node.request(request, self._target_node_id, self._on_response, priority=REQUEST_PRIORITY)
        except Exception as ex:
            show_error('Node error', 'Could not send param get request', ex, self)
        else:
            self.show_message('Fetch request sent')

    def _do_send(self):
        value_type = dronecan.get_active_union_field(self._param_struct.value)

        try:
            if value_type == 'integer_value':
                if hasattr(self._value_widget, 'value'):
                    value = int(self._value_widget.value())
                else:
                    value = int(self._value_widget.text())
                self._param_struct.value.integer_value = value
            elif value_type == 'real_value':
                value = float(self._value_widget.text())
                self._param_struct.value.real_value = value
            elif value_type == 'boolean_value':
                value = bool(self._value_widget.isChecked())
                self._param_struct.value.boolean_value = value
            elif value_type == 'string_value':
                if type(self._value_widget) == QPlainTextEdit:
                    value = self._value_widget.toPlainText()
                    if self._is_tune_editor:
                        melody_string = value
                        try:
                            melody_eeprom_struct = AM32_Rtttl.to_am32_startup_melody(melody_string, 128)
                            value = melody_eeprom_struct['data']
                        except Exception as ex:
                            show_error('Invalid Param', 'Detail:', ex, self)
                            return
                else:
                    value = self._value_widget.text()
                self._param_struct.value.string_value = value
            else:
                raise RuntimeError('This is not happening!')
        except Exception as ex:
            show_error('Format error', 'Could not parse value', ex, self)
            return

        try:
            request = dronecan.uavcan.protocol.param.GetSet.Request(name=self._param_struct.name,
                                                           value=self._param_struct.value)
            logger.info('Sending param set request: %s', request)
            self._node.request(request, self._target_node_id, self._on_response, priority=REQUEST_PRIORITY)
        except Exception as ex:
            show_error('Node error', 'Could not send param set request', ex, self)
        else:
            self.show_message('Set request sent')


class ConfigParams(QGroupBox):
    VALUE_COLUMN = 3

    def __init__(self, parent, node, target_node_id):
        super(ConfigParams, self).__init__(parent)
        self.setTitle('Configuration parameters (double click to change)')

        self._node = node
        self._target_node_id = target_node_id

        # Pipelined fetch state
        self._fetch_in_progress = False
        self._fetch_generation = 0
        self._next_index_to_send = 0
        self._end_index = None
        self._pending = {}   # {index: retry_count}
        self._received = {}  # {index: response} buffered awaiting in-order flush

        # Paced param load state
        self._load_in_progress = False
        self._load_generation = 0
        self._load_queue = deque()  # ParamChange entries not yet sent
        self._load_in_flight = {}   # {index: retry_count}
        self._load_total = 0
        self._load_done = 0
        self._load_failed = []
        self._load_adjusted = []
        self._load_not_found = []
        self._load_unknown = ''
        self._load_consecutive_timeouts = 0

        self._read_all_button = make_icon_button('fa6s.arrows-rotate', 'Fetch all config parameters from the node', self,
                                                 text='Fetch All', on_clicked=self._do_reload)

        opcodes = dronecan.uavcan.protocol.param.ExecuteOpcode.Request()

        self._save_button = \
            make_icon_button('fa6s.database', 'Commit configuration to the non-volatile storage [OPCODE_SAVE]', self,
                             text='Store All', on_clicked=partial(self._do_execute_opcode, opcodes.OPCODE_SAVE))

        self._erase_button = \
            make_icon_button('fa6s.eraser', 'Clear the non-volatile configuration storage [OPCODE_ERASE]', self,
                             text='Erase All', on_clicked=partial(self._do_execute_opcode, opcodes.OPCODE_ERASE))

        self._save_to_file = make_icon_button('',
                                              'Save Parameters to File',
                                                self, text='Save To File', on_clicked=self._do_save_to_file)

        self._load_from_file = make_icon_button('',
                                                'Load Parameters From File',
                                                self, text='Load From File', on_clicked=self._do_load_from_file)
        
        columns = [
            BasicTable.Column('Idx',
                              lambda m: m[0]),
            BasicTable.Column('Name',
                              lambda m: m[1].name,
                              resize_mode=QHeaderView.Stretch),
            BasicTable.Column('Type',
                              lambda m: dronecan.get_active_union_field(m[1].value).replace('_value', '')),
            BasicTable.Column('Value',
                              lambda m: render_union(m[1].value, AM32_Rtttl.is_am32_melody_param(m[1])),
                              resize_mode=QHeaderView.Stretch),
            BasicTable.Column('Default',
                              lambda m: render_union(m[1].default_value)),
            BasicTable.Column('Min',
                              lambda m: render_union(m[1].min_value)),
            BasicTable.Column('Max',
                              lambda m: render_union(m[1].max_value)),
        ]

        self._table = BasicTable(self, columns, multi_line_rows=True, font=get_monospace_font())
        self._table.cellDoubleClicked.connect(lambda row, col: self._do_edit_param(row))
        self._table.on_enter_pressed = self._on_cell_enter_pressed

        self._name_filter = QLineEdit(self)
        self._name_filter.setPlaceholderText('Filter parameters by name')
        self._name_filter.setToolTip('Show only parameters whose name contains this text (case-insensitive)')
        self._name_filter.setClearButtonEnabled(True)
        self._name_filter.textChanged.connect(self._apply_name_filter)

        self._params = []

        layout = QVBoxLayout(self)
        controls_layout = QHBoxLayout(self)
        controls_layout.addWidget(self._read_all_button, 1)
        controls_layout.addWidget(self._save_button, 1)
        controls_layout.addWidget(self._erase_button, 1)
        layout.addLayout(controls_layout)
        controls_layout = QHBoxLayout(self)
        controls_layout.addWidget(self._save_to_file, 1)
        controls_layout.addWidget(self._load_from_file, 1)
        layout.addLayout(controls_layout)
        layout.addWidget(self._name_filter)
        layout.addWidget(self._table)
        self.setLayout(layout)

    def _row_matches_name_filter(self, row):
        needle = self._name_filter.text().strip().lower()
        return not needle or needle in str(self._params[row].name).lower()

    def _apply_name_filter(self, *_):
        for row in range(len(self._params)):
            self._table.setRowHidden(row, not self._row_matches_name_filter(row))

    def _on_cell_enter_pressed(self, list_of_row_col_pairs):
        unique_rows = set([row for row, _col in list_of_row_col_pairs])
        if len(unique_rows) == 1:
            self._do_edit_param(list(unique_rows)[0])

    def _do_edit_param(self, index):
        def update_callback(value, is_melody=False):
            if is_melody:
                melody_string = "Valid!"
                try:
                    melody_string = AM32_Rtttl.get_melody_string_from_dronecan_param_value(value)
                except:
                    print('Valid melody String')
                self._table.item(index, self.VALUE_COLUMN).setText(melody_string)
            else:
                self._table.item(index, self.VALUE_COLUMN).setText(str(value))

        win = ConfigParamEditWindow(self, self._node, self._target_node_id, self._params[index], update_callback)
        win.show()

    def _send_param_request(self, index, retry_count, generation):
        '''Send a single GetSet request for `index`. Returns True on success.'''
        if generation != self._fetch_generation:
            return False  # fetch was aborted or restarted
        self._pending[index] = retry_count
        try:
            self._node.request(dronecan.uavcan.protocol.param.GetSet.Request(index=index),
                               self._target_node_id,
                               partial(self._on_fetch_response, index, generation),
                               priority=REQUEST_PRIORITY)
            return True
        except Exception as ex:
            logger.error('Param fetch send error', exc_info=True)
            self.window().show_message('Could not send param get request for index %d: %r', index, ex)
            self._pending.pop(index, None)
            self._abort_fetch()
            return False

    def _send_next_param_request(self):
        '''Send the next not-yet-requested index, if any remain.'''
        if self._end_index is not None and self._next_index_to_send >= self._end_index:
            return False
        index = self._next_index_to_send
        self._next_index_to_send += 1
        return self._send_param_request(index, 0, self._fetch_generation)

    def _flush_received(self):
        '''Move contiguous responses from the receive buffer into the table.'''
        next_idx = len(self._params)
        while next_idx in self._received:
            resp = self._received.pop(next_idx)
            self._params.append(resp)
            self._table.setRowCount(self._table.rowCount() + 1)
            self._table.set_row(self._table.rowCount() - 1, (next_idx, resp))
            self._table.setRowHidden(next_idx, not self._row_matches_name_filter(next_idx))
            next_idx += 1

    def _try_finish_fetch(self):
        if not self._fetch_in_progress:
            return
        if self._end_index is not None and not self._pending:
            self._flush_received()
            self._fetch_in_progress = False
            self.window().show_message('%d params fetched successfully', len(self._params))

    def _abort_fetch(self):
        if not self._fetch_in_progress:
            return
        self._fetch_in_progress = False
        # bump generation so any in-flight retries/responses are ignored
        self._fetch_generation += 1

    def _on_fetch_response(self, index, generation, e):
        if generation != self._fetch_generation:
            return  # stale response from a prior/aborted fetch

        if e is None:
            # Timeout. If we've already discovered the end and this index is past it,
            # just drop it silently — the node has no param at this index.
            if self._end_index is not None and index >= self._end_index:
                self._pending.pop(index, None)
                self._try_finish_fetch()
                return
            retry_count = self._pending.get(index, 0) + 1
            if retry_count <= PARAM_FETCH_MAX_RETRIES:
                self._pending[index] = retry_count
                self.window().show_message('Re-requesting index %d (retry %d/%d)',
                                           index, retry_count, PARAM_FETCH_MAX_RETRIES)
                self._node.defer(PARAM_FETCH_RETRY_DELAY,
                                 partial(self._send_param_request, index, retry_count, generation))
            else:
                self.window().show_message('Param fetch failed at index %d: timed out after %d retries',
                                           index, PARAM_FETCH_MAX_RETRIES)
                self._pending.pop(index, None)
                self._abort_fetch()
            return

        self._pending.pop(index, None)

        if len(e.response.name) == 0:
            # End-of-params marker. Record the smallest empty index seen.
            if self._end_index is None or index < self._end_index:
                self._end_index = index
            self._try_finish_fetch()
            return

        self._received[index] = e.response
        self._flush_received()

        # Refill the pipeline slot freed by this response
        self._send_next_param_request()
        self.window().show_message('Fetching params... %d received, %d in flight',
                                   len(self._params), len(self._pending))
        self._try_finish_fetch()

    def _do_reload(self):
        if self._fetch_in_progress:
            self.window().show_message('Param fetch already in progress')
            return
        if self._load_in_progress:
            self.window().show_message('Wait for the param load to finish before fetching')
            return
        self._fetch_generation += 1
        self._fetch_in_progress = True
        self._next_index_to_send = 0
        self._end_index = None
        self._pending = {}
        self._received = {}
        self._table.setRowCount(0)
        self._params = []
        self.window().show_message('Param fetch started (pipeline depth %d)', PARAM_FETCH_PIPELINE_DEPTH)
        for _ in range(PARAM_FETCH_PIPELINE_DEPTH):
            if not self._send_next_param_request():
                break

    def param_as_string(self, value, is_melody=False):
        value_type = dronecan.get_active_union_field(value)

        if value_type == 'integer_value':
            return str(value.integer_value)
        elif value_type == 'real_value':
            return str(value.real_value)
        elif value_type == 'boolean_value':
            return 'True' if value.boolean_value else 'False'
        elif value_type == 'string_value':
            if is_melody:
                melody_string = "Valid!"
                try:
                    melody_string = AM32_Rtttl.get_melody_string_from_dronecan_param_value(value.string_value)
                except:
                    print('Valid melody String')
                return melody_string
            else:
                return value.string_value
        else:
            raise RuntimeError('invalid param value type')
            
    def _do_save_to_file(self):
        '''save parameters to a file'''
        param_file = QFileDialog().getSaveFileName(self, 'Select param file', '',
                                                   'Parameter files (*.parm);;All files (*.*)')
        if not param_file[0]:
            return
        param_file = normalize_local_path(param_file[0])
        print("save to file", param_file)
        f = open(param_file, "w")
        for p in self._params:
            value = p.value
            name = p.name
            value_string = self.param_as_string(value, AM32_Rtttl.is_am32_melody_param(p))
            if value_string:
                f.write("%s %s\n" % (name, value_string))
        f.close()

    def _do_load_from_file(self):
        '''load parameters from a file, or cancel the load in progress'''
        if self._load_in_progress:
            self.cancel_param_load()
            return
        if self._fetch_in_progress:
            self.window().show_message('Wait for the param fetch to finish')
            return
        if not self._params:
            self.window().show_message('Fetch the params from the node before loading a file')
            return
        param_file = QFileDialog().getOpenFileName(self, 'Select param file', '',
                                                   'Parameter files (*.parm);;All files (*.*)')
        if not param_file[0]:
            return

        param_file = normalize_local_path(param_file[0])
        print("load from file", param_file)
        try:
            with open(param_file, "r") as f:
                changes, unknown_names = build_param_load_changes(f.readlines(), self._params)
        except Exception as ex:
            show_error('Invalid Param', 'Could not load %s; no params were sent.' % param_file, ex, self)
            return
        if unknown_names:
            logger.warning('Param file %s has params the node does not have: %s',
                           param_file, ', '.join(unknown_names))
        self._start_param_load(changes, unknown_names)

    def is_param_load_in_progress(self):
        return self._load_in_progress

    def param_load_progress(self):
        '''(params done, params to load) for the load in progress.'''
        return self._load_done, self._load_total

    def cancel_param_load(self):
        self._finish_param_load('cancelled')

    def _start_param_load(self, changes, unknown_names=()):
        '''Send the param changes to the node, pacing requests by the node's responses.

        Each set is addressed by name: the DSDL reserves index access for listing params, and common
        node implementations (e.g. AP_Periph, AM32) ignore a set that carries no name.
        '''
        unknown = _describe_unknown_names(unknown_names)
        if not changes:
            if unknown:
                self.window().show_message('No params loaded: %s', unknown)
            else:
                self.window().show_message('Param file matches the node; nothing to load')
            return
        self._load_generation += 1
        self._load_in_progress = True
        self._load_queue = deque(changes)
        self._load_in_flight = {}
        self._load_total = len(changes)
        self._load_done = 0
        self._load_failed = []
        self._load_adjusted = []
        self._load_not_found = []
        self._load_unknown = unknown
        self._load_consecutive_timeouts = 0
        self._load_from_file.setText('Cancel Load')
        self.window().show_message('Loading %d params', self._load_total)
        for _ in range(PARAM_LOAD_PIPELINE_DEPTH):
            if not self._send_next_param_set():
                break

    def _send_next_param_set(self):
        '''Send the next queued change, if any remain. Returns True if a request was sent.'''
        if not self._load_in_progress or not self._load_queue:
            return False
        return self._send_param_set(self._load_queue.popleft(), 0, self._load_generation)

    def _send_param_set(self, change, retry_count, generation):
        if generation != self._load_generation:
            return False  # load was aborted
        self._load_in_flight[change.index] = retry_count
        request = dronecan.uavcan.protocol.param.GetSet.Request(name=change.name, value=change.value)
        try:
            self._node.request(request, self._target_node_id,
                               partial(self._on_param_set_response, change, generation),
                               priority=REQUEST_PRIORITY)
        except Exception as ex:
            logger.error('Param set send error', exc_info=True)
            self._load_in_flight.pop(change.index, None)
            self._finish_param_load('could not send param set request for %s: %r' % (change.name, ex))
            return False
        return True

    def _on_param_set_response(self, change, generation, e):
        if generation != self._load_generation:
            return  # stale response from a finished or aborted load
        try:
            self._handle_param_set_response(change, e)
        except Exception as ex:
            # Never leave a load half running: an exception here would otherwise propagate into the
            # node's spin loop and stop the load with no summary.
            logger.error('Param set response handling error', exc_info=True)
            self._finish_param_load('internal error: %r' % ex)

    def _handle_param_set_response(self, change, e):
        if e is None:
            retry_count = self._load_in_flight.get(change.index, 0) + 1
            if retry_count <= PARAM_LOAD_MAX_RETRIES:
                self._load_in_flight[change.index] = retry_count
                self.window().show_message('Re-sending %s (retry %d/%d)',
                                           change.name, retry_count, PARAM_LOAD_MAX_RETRIES)
                self._node.defer(PARAM_LOAD_RETRY_DELAY,
                                 partial(self._send_param_set, change, retry_count, self._load_generation))
                return
            self._load_in_flight.pop(change.index, None)
            logger.error('Param set for %s timed out after %d retries', change.name, PARAM_LOAD_MAX_RETRIES)
            self._load_failed.append(change.name)
            self._load_done += 1
            self._load_consecutive_timeouts += 1
            if self._load_consecutive_timeouts >= PARAM_LOAD_MAX_CONSECUTIVE_TIMEOUTS:
                self._finish_param_load('node stopped responding')
                return
        else:
            self._load_in_flight.pop(change.index, None)
            self._load_consecutive_timeouts = 0
            self._load_done += 1
            response = e.response
            if str(response.name) != change.name:
                # An empty name means the node has no param by that name (any more).
                logger.error('Param set for %s: node replied with name %r', change.name, str(response.name))
                self._load_not_found.append(change.name)
            else:
                self._params[change.index] = response
                self._table.set_row(change.index, (change.index, response))
                # set_row() shows the row again; keep the name filter applied
                self._table.setRowHidden(change.index, not self._row_matches_name_filter(change.index))
                if param_values_equal(response.value, change.value):
                    logger.info('set %s to %s', change.name, self.param_as_string(response.value))
                else:
                    logger.warning('set %s: node kept %s', change.name, dronecan.to_yaml(response.value))
                    self._load_adjusted.append(change.name)

        self._send_next_param_set()
        if not self._load_in_progress:
            return  # the send failed and ended the load
        if not self._load_in_flight:
            self._finish_param_load()
        else:
            self.window().show_message('Loading params... %d of %d', self._load_done, self._load_total)

    def _finish_param_load(self, abort_reason=None):
        if not self._load_in_progress:
            return
        self._load_in_progress = False
        self._load_generation += 1  # ignore anything still in flight
        self._load_queue = deque()
        self._load_in_flight = {}

        not_set = len(self._load_failed) + len(self._load_adjusted) + len(self._load_not_found)
        summary = '%d of %d params set' % (self._load_done - not_set, self._load_total)
        if self._load_adjusted:
            summary += '; node kept a different value for %s' % ', '.join(self._load_adjusted)
        if self._load_not_found:
            summary += '; not found on the node: %s' % ', '.join(self._load_not_found)
        if self._load_failed:
            summary += '; timed out: %s' % ', '.join(self._load_failed)
        if self._load_unknown:
            summary += '; %s' % self._load_unknown
        if abort_reason:
            message = 'Param load stopped (%s) after %s' % (abort_reason, summary)
        else:
            message = 'Param load finished: %s' % summary
        logger.info(message)
        try:
            self._load_from_file.setText('Load From File')
            self.window().show_message('%s', message)
        except RuntimeError:
            pass  # the window has been closed; the summary is in the log

    def _do_execute_opcode(self, opcode):
        request = dronecan.uavcan.protocol.param.ExecuteOpcode.Request(opcode=opcode)
        opcode_str = dronecan.value_to_constant_name(request, 'opcode', keep_literal=True)

        if not request_confirmation('Confirm opcode execution',
                                    'Do you really want to execute param opcode %s?' % opcode_str, self):
            return

        def callback(e):
            if e is None:
                self.window().show_message('Opcode execution response for %s has timed out', opcode_str)
            else:
                self.window().show_message('Opcode execution response for %s: %s', opcode_str, e.response)

        try:
            self._node.request(request, self._target_node_id, callback, priority=REQUEST_PRIORITY, timeout=5000.0)
            self.window().show_message('Param opcode %s requested', opcode_str)
        except Exception as ex:
            show_error('Node error', 'Could not send param opcode execution request', ex, self)


class NodePropertiesWindow(QDialog):
    def __init__(self, parent, node, target_node_id, file_server_widget, node_monitor,
                 dynamic_node_id_allocator_widget):
        super(NodePropertiesWindow, self).__init__(parent)
        self.setAttribute(Qt.WA_DeleteOnClose)              # This is required to stop background timers!
        self.setWindowTitle('Node Properties [%d]' % target_node_id)
        self.setMinimumWidth(640)

        self._target_node_id = target_node_id
        self._node = node
        self._file_server_widget = file_server_widget

        self._info_box = InfoBox(self, target_node_id, node_monitor)
        self._controls = Controls(self, node, target_node_id, file_server_widget, dynamic_node_id_allocator_widget)
        self._config_params = ConfigParams(self, node, target_node_id)

        self._status_bar = QStatusBar(self)
        self._status_bar.setSizeGripEnabled(False)

        layout = QVBoxLayout(self)
        layout.addWidget(self._info_box)
        layout.addWidget(self._controls)
        layout.addWidget(self._config_params)
        layout.addWidget(self._status_bar)

        left, top, right, bottom = layout.getContentsMargins()
        bottom = 0
        layout.setContentsMargins(left, top, right, bottom)

        self.setLayout(layout)

    def show_message(self, text, *fmt, duration=0):
        self._status_bar.showMessage(text % fmt, duration * 1000)

    def _confirm_stop_param_load(self):
        '''If a param load is running, ask whether to stop it. Returns True if the window may close.'''
        if not self._config_params.is_param_load_in_progress():
            return True
        done, total = self._config_params.param_load_progress()
        if not request_confirmation('Param load in progress',
                                    'Only %d of %d params have been loaded. Closing stops the load and leaves '
                                    'the node partly configured. Close anyway?' % (done, total), self):
            return False
        self._config_params.cancel_param_load()
        return True

    def closeEvent(self, event):
        if self._confirm_stop_param_load():
            super(NodePropertiesWindow, self).closeEvent(event)
        else:
            event.ignore()

    def reject(self):
        # Escape closes a dialog through reject(), not closeEvent()
        if self._confirm_stop_param_load():
            super(NodePropertiesWindow, self).reject()

    @property
    def target_node_id(self):
        return self._target_node_id

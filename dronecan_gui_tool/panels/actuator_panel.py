#
# Copyright (C) 2021  UAVCAN Development Team  <uavcan.org>
#
# This software is distributed under the terms of the MIT License.
#
# Author: Tom Pittenger <magicrub@gmail.com>
#

import math
import time
from collections import deque

import dronecan
from functools import partial
from PyQt6.QtWidgets import QVBoxLayout, QHBoxLayout, QWidget, QLabel, QDialog, QSlider, QSpinBox, QDoubleSpinBox, QCheckBox, \
    QPlainTextEdit, QComboBox, QGridLayout, QFrame, QScrollArea, QApplication, QAbstractButton, QAbstractSpinBox
from PyQt6.QtCore import QEvent, QSignalBlocker, QSize, QTimer, Qt
from PyQt6.QtGui import QPainter, QPen
from logging import getLogger
from ..widgets import make_icon_button, get_icon, get_monospace_font

__all__ = 'PANEL_NAME', 'spawn', 'get_icon'

PANEL_NAME = 'Actuator Panel'


logger = getLogger(__name__)

_singleton = None


class AngleGauge(QWidget):
    """Rotary feedback, zero at twelve o'clock and positive clockwise."""
    def __init__(self, parent):
        super().__init__(parent)
        self.setFixedSize(90, 90)
        self.setToolTip('Measured angle in degrees. Zero is up, positive is clockwise.')
        self.angle = None

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.translate(45, 45)
        palette = self.palette()
        painter.setPen(QPen(palette.mid().color(), 1))
        painter.drawEllipse(-41, -41, 82, 82)
        for tick in range(24):
            major = tick % 6 == 0
            painter.setPen(QPen(palette.text().color() if major else palette.mid().color(), 2 if major else 1))
            painter.drawLine(0, -41, 0, -34 if major else -37)
            painter.rotate(15)
        if self.angle is not None:
            color = palette.highlight().color()
            painter.setPen(QPen(color, 3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawArc(-41, -41, 82, 82, 90 * 16, -round(max(-360, min(360, self.angle)) * 16))
            painter.rotate(self.angle)
            painter.drawLine(0, 0, 0, -32)
            painter.setBrush(color)
            painter.drawEllipse(-3, -3, 6, 6)


class ActuatorTelemetry(QWidget):
    TIMEOUT = 2.0

    def __init__(self, parent):
        super().__init__(parent)
        self.gauge = AngleGauge(self)
        self.angle = QLabel(self)
        font = self.angle.font()
        font.setBold(True)
        self.angle.setFont(font)
        self.source = QLabel(self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        layout.addWidget(self.source, alignment=Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.gauge, alignment=Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.angle, alignment=Qt.AlignmentFlag.AlignCenter)
        fields = QGridLayout()
        # Keep the width steady for typical readings. Larger ones widen it.
        metrics = self.fontMetrics()
        layout.addStrut(metrics.horizontalAdvance('Node 127 · 1000 Hz'))
        fields.setColumnMinimumWidth(1, metrics.horizontalAdvance('-99999.9 °/s'))
        self.values = []
        for row, name in enumerate(('Speed', 'Torque', 'Load', 'Voltage', 'Current', 'Temp')):
            label = QLabel(self)
            label.setAlignment(Qt.AlignmentFlag.AlignRight)
            fields.addWidget(QLabel(name, self), row, 0)
            fields.addWidget(label, row, 1)
            self.values.append(label)
        layout.addLayout(fields)
        self.clear()
        self.hide()

    def clear(self):
        # Match circuit/device ID *and* source node. Different actuators can
        # share a CAN node, and unrelated nodes may reuse these IDs.
        self.status = {}
        self.circuit = {}
        self.temperature = {}
        self.frames = {}
        self.refresh()

    def receive(self, source, kind, message, timestamp):
        if kind == 'status':
            self.status[source] = (timestamp, message)
            if source not in self.frames:
                self.frames[source] = deque(maxlen=4096)
            self.frames[source].append(timestamp)
        elif kind == 'circuit':
            self.circuit[source] = (timestamp, message)
        else:
            self.temperature[source] = (timestamp, message)

    def refresh(self):
        now = time.monotonic()
        for cache in (self.status, self.circuit, self.temperature):
            for source in list(cache):
                if now - cache[source][0] >= self.TIMEOUT:
                    del cache[source]
        for source in list(self.frames):
            frames = self.frames[source]
            while frames and now - frames[0] >= 1.0:
                frames.popleft()
            if source not in self.status:
                del self.frames[source]
        if len(self.status) != 1:
            self.source.setText('ID conflict' if self.status else 'No feedback')
            self.display(None, ['—'] * len(self.values))
            return
        source, (_, msg) = next(iter(self.status.items()))
        self.source.setText(f'Node {source} · {len(self.frames[source])} Hz')

        def value(number, unit, decimals=1):
            return f'{number:.{decimals}f} {unit}' if math.isfinite(number) else '—'

        angle = math.degrees(msg.position) if math.isfinite(msg.position) else None
        load = '—' if msg.power_rating_pct == msg.POWER_RATING_PCT_UNKNOWN else f'{msg.power_rating_pct} %'
        voltage = current = temperature = '—'
        if source in self.circuit:
            power = self.circuit[source][1]
            voltage = value(power.voltage, 'V', 2)
            current = value(power.current, 'A', 3)
        if source in self.temperature:
            temperature = value(self.temperature[source][1].temperature - 273.15, '°C')
        self.display(angle, [value(math.degrees(msg.speed), '°/s'), value(msg.force, 'Nm', 2),
                             load, voltage, current, temperature])

    def display(self, angle, values):
        if angle != self.gauge.angle:
            self.gauge.angle = angle
            self.gauge.update()
        self.angle.setText('—' if angle is None else f'{angle:+.2f}°')
        for label, text in zip(self.values, values):
            label.setText(text)


class PercentSlider(QWidget):
    def __init__(self, parent):
        super(PercentSlider, self).__init__(parent)

        self._slider = QSlider(Qt.Vertical, self)
        self._slider.setMinimum(-1000)
        self._slider.setMaximum(1000)
        self._slider.setValue(0)
        self._slider.setTickInterval(1000)
        self._slider.setTickPosition(QSlider.TicksBothSides)
        self._slider.valueChanged.connect(lambda: self._spinbox.setValue(self._slider.value()/1000.0))
        sp = self._slider.sizePolicy()
        sp.setRetainSizeWhenHidden(True)
        self._slider.setSizePolicy(sp)

        self._spinbox = QDoubleSpinBox(self)
        self._spinbox.setMinimum(-1)
        self._spinbox.setMaximum(1)
        self._spinbox.setValue(0)
        self._spinbox.setDecimals(3)
        self._spinbox.setSingleStep(0.001)
        self._spinbox.valueChanged.connect(self._sync_slider)

        self._zero_button = make_icon_button('fa6.hand', 'Zero setpoint', self, text = 'Zero', on_clicked=self.zero)

        self._actuator_id = QSpinBox(self)
        self._actuator_id.setMinimum(0)
        self._actuator_id.setMaximum(255)
        self._actuator_id.setValue(0)
        self._actuator_id.setPrefix('ID: ')

        self._enabled = QCheckBox('Enabled', self)
        self._enabled.setGeometry(0, 0, 10, 10)

        self._command_type = QComboBox(self)
        for label, value in (('UNITLESS', 0), ('POSITION (rad or m)', 1), ('FORCE', 2),
                             ('SPEED (rad/s or m/s)', 3), ('PWM', 4)):
            self._command_type.addItem(label, value)
        self._command_type.currentIndexChanged.connect(self._on_command_type_changed)

        layout = QVBoxLayout(self)
        self.telemetry = ActuatorTelemetry(self)
        self._actuator_id.valueChanged.connect(self.telemetry.clear)
        sub_layout = QHBoxLayout()
        sub_layout.addWidget(self.telemetry)
        sub_layout.addStretch()
        sub_layout.addWidget(self._slider)
        sub_layout.addStretch()
        layout.addLayout(sub_layout)
        layout.addWidget(self._spinbox)
        layout.addWidget(self._zero_button)
        layout.addWidget(self._actuator_id)
        layout.addWidget(self._command_type)
        layout.addWidget(self._enabled)
        self.setLayout(layout)

        for control in (self._slider, self._spinbox, self._zero_button, self._actuator_id,
                        self._command_type, self._enabled):
            control.installEventFilter(parent)
            if isinstance(control, QAbstractSpinBox):
                control.lineEdit().installEventFilter(parent)

    def minimumSizeHint(self):
        return super().minimumSizeHint().expandedTo(QSize(0, 400))

    def zero(self):
        self._spinbox.setValue(0)

    def get_value(self):
        return self._spinbox.value()

    def get_actuator_id(self):
        return self._actuator_id.value()

    def is_enabled(self):
        return self._enabled.isChecked()

    def get_command_type(self):
        return self._command_type.currentData()

    def _sync_slider(self):
        # The slider can only represent unitless commands. Let the spin box
        # retain the full range of physical and PWM setpoints.
        if self.get_command_type() == 0:
            # Writing back to the editor would reformat a partially typed value.
            with QSignalBlocker(self._slider):
                self._slider.setValue(round(self._spinbox.value() * 1000))

    def _on_command_type_changed(self):
        # Require confirmation in the new units. Zero is not neutral for PWM.
        self._enabled.setChecked(False)
        is_unitless = self._command_type.currentData() == 0
        self._slider.setEnabled(is_unitless)
        self._slider.setVisible(is_unitless)
        self._zero_button.setEnabled(is_unitless)
        self._spinbox.setValue(0)
        if is_unitless:
            self._spinbox.setMinimum(-1)
            self._spinbox.setMaximum(1)
            self._spinbox.setDecimals(3)
            self._spinbox.setSingleStep(0.001)
            self._sync_slider()
        else:
            self._spinbox.setDecimals(3)
            self._spinbox.setRange(-65504, 65504)  # DroneCAN command_value is float16
            self._spinbox.setSingleStep(1)


class ChannelScrollArea(QScrollArea):
    def focusNextPrevChild(self, forward):
        # FocusIn scrolls the whole control. Skip QScrollArea's second
        # scroll to the text cursor, which can clip a spin box again.
        return QWidget.focusNextPrevChild(self, forward)

    def control_visible(self, control):
        target = control.size().boundedTo(self.viewport().size())
        return control.visibleRegion().boundingRect().size() == target

    def reveal_control(self, control):
        viewport = self.viewport()
        delta = control.mapTo(viewport, control.rect().center()) - viewport.rect().center()
        horizontal = self.horizontalScrollBar()
        vertical = self.verticalScrollBar()
        horizontal.setValue(horizontal.value() + (-delta.x() if self.isRightToLeft() else delta.x()))
        vertical.setValue(vertical.value() + delta.y())

    def wheelEvent(self, event):
        QApplication.sendEvent(self.horizontalScrollBar(), event)


class ActuatorPanel(QDialog):
    DEFAULT_INTERVAL = 0.1
    _PASS_THROUGH_KEYS = {
        Qt.Key.Key_Tab, Qt.Key.Key_Backtab, Qt.Key.Key_Escape,
        Qt.Key.Key_Shift, Qt.Key.Key_Control, Qt.Key.Key_Alt, Qt.Key.Key_Meta, Qt.Key.Key_AltGr,
        Qt.Key.Key_Super_L, Qt.Key.Key_Super_R, Qt.Key.Key_Hyper_L, Qt.Key.Key_Hyper_R,
        Qt.Key.Key_CapsLock, Qt.Key.Key_NumLock, Qt.Key.Key_ScrollLock,
    }

    def __init__(self, parent, node):
        super(ActuatorPanel, self).__init__(parent)
        self.setWindowTitle('Actuator Management Panel')
        self.setAttribute(Qt.WA_DeleteOnClose)              # This is required to stop background timers!

        self._node = node

        self._blocked_keys = set()
        self._sliders = [PercentSlider(self) for _ in range(4)]

        self._num_sliders = QSpinBox(self)
        self._num_sliders.setMinimum(len(self._sliders))
        self._num_sliders.setMaximum(20)
        self._num_sliders.setValue(len(self._sliders))
        self._num_sliders.valueChanged.connect(self._update_number_of_sliders)

        self._bcast_interval = QDoubleSpinBox(self)
        self._bcast_interval.setMinimum(0.01)
        self._bcast_interval.setMaximum(9.9)
        self._bcast_interval.setSingleStep(0.01)
        self._bcast_interval.setValue(self.DEFAULT_INTERVAL)
        self._bcast_interval.valueChanged.connect(
            lambda: self._bcast_timer.setInterval(int(self._bcast_interval.value() * 1e3)))

        self._stop_all = make_icon_button('fa6.hand', 'Zero all channels', self, text='Zero All',
                                          on_clicked=self._do_stop_all)

        self._pause = make_icon_button('fa6s.pause', 'Pause publishing', self, checkable=True, text='Pause')

        self._show_telemetry = QCheckBox('Show telemetry', self)
        self._show_telemetry.setToolTip(
            'Rotary actuator feedback by ID, independent of command publishing.\n'
            'This panel matches circuit and device IDs to the actuator ID on the same node.\n'
            'DSDL does not require this convention.')
        self._show_telemetry.toggled.connect(self._toggle_telemetry)
        self._handlers = []
        self._bus = None
        self.destroyed.connect(partial(self._remove_handlers, self._handlers))
        self._feedback_timer = QTimer(self)
        self._feedback_timer.timeout.connect(self._refresh_telemetry)
        self.finished.connect(self._on_finished)

        self._msg_viewer = QPlainTextEdit(self)
        self._msg_viewer.setReadOnly(True)
        self._msg_viewer.setLineWrapMode(QPlainTextEdit.NoWrap)
        self._msg_viewer.setFont(get_monospace_font())
        self._msg_viewer.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._msg_viewer.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)

        self._bcast_timer = QTimer(self)
        self._bcast_timer.start(int(self.DEFAULT_INTERVAL * 1e3))
        self._bcast_timer.timeout.connect(self._do_broadcast)

        layout = QVBoxLayout(self)

        self._telemetry_notice = QLabel('Turn off Low Bandwidth in Adapter Settings to receive actuator telemetry.', self)
        self._telemetry_notice.hide()
        layout.addWidget(self._telemetry_notice)

        # Scroll the channels if they are wider than the screen
        self._slider_area = ChannelScrollArea(self)
        self._slider_area.setWidgetResizable(True)
        self._slider_area.setFrameShape(QFrame.Shape.NoFrame)
        self._slider_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        channels = QWidget(self)
        self._slider_layout = QHBoxLayout(channels)
        self._slider_layout.setContentsMargins(0, 0, 0, 0)
        for sl in self._sliders:
            self._slider_layout.addWidget(sl)
        self._slider_area.setWidget(channels)
        layout.addWidget(self._slider_area, 1)

        layout.addWidget(self._stop_all)

        controls_layout = QHBoxLayout()
        controls_layout.addWidget(QLabel('Channels:', self))
        controls_layout.addWidget(self._num_sliders)
        controls_layout.addWidget(QLabel('Broadcast interval:', self))
        controls_layout.addWidget(self._bcast_interval)
        controls_layout.addWidget(QLabel('sec', self))
        controls_layout.addWidget(self._show_telemetry)
        controls_layout.addStretch()
        controls_layout.addWidget(self._pause)
        layout.addLayout(controls_layout)

        layout.addWidget(QLabel('Generated message:', self))
        layout.addWidget(self._msg_viewer)

        self.setLayout(layout)
        self.resize(self.minimumWidth(), self.minimumHeight())
        self._fit_width()

    def eventFilter(self, watched, event):
        # Let the scroll area handle the whole gesture, including vertical-only events.
        if event.type() == QEvent.Type.Wheel:
            event.ignore()
            return True
        if (event.type() == QEvent.Type.FocusIn
                and event.reason() in (Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason)
                and not self._slider_area.control_visible(watched)):
            self._slider_area.reveal_control(watched)
        if (event.type() in (QEvent.Type.ShortcutOverride, QEvent.Type.KeyPress, QEvent.Type.KeyRelease)
                and event.key() not in self._PASS_THROUGH_KEYS
                and self._block_channel_key(watched, event)):
            return True
        return super().eventFilter(watched, event)

    def _block_channel_key(self, control, event):
        # The editor can receive keys directly. Reveal the whole spin box.
        control = control.focusProxy() or control
        key = event.key()
        if event.type() == QEvent.Type.KeyPress and not event.isAutoRepeat():
            self._blocked_keys.discard(key)
        if key not in self._blocked_keys and self._slider_area.control_visible(control):
            return False

        # Reveal on the press, after ShortcutOverride. Return and Enter
        # can activate a default Zero button even from a spin box.
        if event.type() == QEvent.Type.KeyPress and key not in self._blocked_keys:
            self._slider_area.reveal_control(control)
            if isinstance(control, QAbstractSpinBox) and key not in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                return False
            self._blocked_keys.add(key)
        elif event.type() == QEvent.Type.KeyRelease:
            if not event.isAutoRepeat():
                self._blocked_keys.discard(key)
            # Qt needs the release to stop the spin box's repeat timer.
            if isinstance(control, QAbstractSpinBox):
                return False
            if isinstance(control, QAbstractButton):
                control.setDown(False)
        event.accept()
        return True

    def keyPressEvent(self, event):
        # Qt can click a default Zero button directly, bypassing its key filter.
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            for slider in self._sliders:
                if slider._zero_button.isDefault() and self._block_channel_key(slider._zero_button, event):
                    return
        super().keyPressEvent(event)

    def _fit_width(self):
        for slider in self._sliders:
            slider.layout().activate()
        self._slider_layout.activate()
        channels = self._slider_area.widget().minimumSizeHint()
        self._slider_area.setMinimumHeight(channels.height() + self._slider_area.horizontalScrollBar().sizeHint().height())
        self.layout().activate()
        margins = self.layout().contentsMargins()
        width = max(channels.width() + margins.left() + margins.right(), self.minimumSizeHint().width())
        available = self.screen().availableGeometry()
        frame_width = self.frameGeometry().width() - self.width()
        self.resize(min(width, available.width() - frame_width), self.height())
        if self.isVisible():
            rightmost = available.right() + 1 - self.frameGeometry().width()
            x = max(available.left(), min(self.x(), rightmost))
            if x != self.x():
                self.move(x, self.y())

    @staticmethod
    def _remove_handlers(handlers):
        for handler in handlers:
            handler.remove()
        handlers.clear()

    def _toggle_telemetry(self, show):
        if show:
            equipment = dronecan.uavcan.equipment
            for dtype, field, kind in ((equipment.actuator.Status, 'actuator_id', 'status'),
                                       (equipment.power.CircuitStatus, 'circuit_id', 'circuit'),
                                       (equipment.device.Temperature, 'device_id', 'temperature')):
                handler = self._node.add_handler(dtype, partial(self._on_feedback, field, kind))
                self._handlers.append(handler)
            self._feedback_timer.start(50)
        else:
            self._feedback_timer.stop()
            self._remove_handlers(self._handlers)
        self._clear_telemetry()
        self._telemetry_notice.setVisible(show and self._telemetry_filtered())
        for slider in self._sliders:
            slider.telemetry.setVisible(show)
        self._fit_width()

    def _clear_telemetry(self):
        self._bus = self._node.can_driver.get_bus()
        self._bus_since = time.monotonic()
        for slider in self._sliders:
            slider.telemetry.clear()

    def _on_feedback(self, field, kind, event):
        # Node and actuator IDs can be reused on another bus
        if self._node.can_driver.get_bus() != self._bus:
            self._clear_telemetry()
        timestamp = min(event.transfer.ts_monotonic, time.monotonic())
        # Transfers queued before the bus change can arrive after the caches were cleared.
        if timestamp < self._bus_since:
            return
        actuator_id = getattr(event.message, field)
        for slider in self._sliders:
            if slider.get_actuator_id() == actuator_id:
                slider.telemetry.receive(event.transfer.source_node_id, kind, event.message, timestamp)

    def _telemetry_filtered(self):
        ids = self._node.can_driver.get_filter_list() if self._bus is not None else None
        return bool(ids) and dronecan.uavcan.equipment.actuator.Status.default_dtid not in ids

    def _refresh_telemetry(self):
        if self._node.can_driver.get_bus() != self._bus:
            self._clear_telemetry()
            return
        filtered = self._telemetry_filtered()
        if filtered != self._telemetry_notice.isVisibleTo(self):
            self._telemetry_notice.setVisible(filtered)
            self._fit_width()
        for slider in self._sliders:
            slider.telemetry.refresh()

    def _do_broadcast(self):
        try:
            if not self._pause.isChecked():
#                msg = dronecan.uavcan.equipment.esc.RawCommand()
                msg = dronecan.uavcan.equipment.actuator.ArrayCommand()
                for sl in self._sliders:
                    if sl.is_enabled() == False:
                        continue
                    msg_cmd = dronecan.uavcan.equipment.actuator.Command()
                    msg_cmd.actuator_id = sl.get_actuator_id()
                    msg_cmd.command_value = sl.get_value()
                    msg_cmd.command_type = sl.get_command_type()
                    msg.commands.append(msg_cmd)

                self._node.broadcast(msg)
                self._msg_viewer.setPlainText(dronecan.to_yaml(msg))
            else:
                self._msg_viewer.setPlainText('Paused')
        except Exception as ex:
            self._msg_viewer.setPlainText('Publishing failed:\n' + str(ex))

    def _do_stop_all(self):
        for sl in self._sliders:
            sl.zero()

    def _update_number_of_sliders(self):
        num_sliders = self._num_sliders.value()

        while len(self._sliders) > num_sliders:
            removee = self._sliders[-1]
            self._sliders = self._sliders[:-1]
            self._slider_layout.removeWidget(removee)
            removee.close()
            removee.deleteLater()

        while len(self._sliders) < num_sliders:
            new = PercentSlider(self)
            new.telemetry.setVisible(self._show_telemetry.isChecked())
            self._slider_layout.addWidget(new)
            self._sliders.append(new)

        self._fit_width()
        # noinspection PyCallByClass,PyTypeChecker
        QTimer.singleShot(200, self._fit_width)

    def _on_finished(self):
        global _singleton
        if _singleton is self:
            _singleton = None
        self._show_telemetry.setChecked(False)


def spawn(parent, node):
    global _singleton
    if _singleton is None:
        _singleton = ActuatorPanel(parent, node)

    _singleton.show()
    _singleton.raise_()
    _singleton.activateWindow()

    return _singleton


get_icon = partial(get_icon, 'fa6s.asterisk')

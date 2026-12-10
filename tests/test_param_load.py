import os
from collections import deque
from types import SimpleNamespace
from unittest.mock import Mock

import dronecan
import pytest

from dronecan_gui_tool.widgets import node_properties
from dronecan_gui_tool.widgets.node_properties import ConfigParams, build_param_load_changes

P = dronecan.uavcan.protocol.param


def make_param(name, **value):
    '''A GetSet response shaped like one decoded off the bus.'''
    response = P.GetSet.Response(name=name, value=P.Value(**value))
    response.default_value = P.Value(empty=P.Empty())
    response.min_value = P.NumericValue(empty=P.Empty())
    response.max_value = P.NumericValue(empty=P.Empty())
    return response


PARAMS = [
    make_param('INT_A', integer_value=1),
    make_param('REAL_B', real_value=0.1),
    make_param('BOOL_C', boolean_value=False),
    make_param('STR_D', string_value='abc'),
]


def test_build_changes_only_includes_differing_params():
    lines = ['INT_A 1\n', '\n', 'REAL_B 0.1\n', 'BOOL_C true\n', 'STR_D xyz\n', 'NOT_ON_NODE 3\n']
    changes, unknown = build_param_load_changes(lines, PARAMS)
    assert [(c.index, c.name) for c in changes] == [(2, 'BOOL_C'), (3, 'STR_D')]
    assert changes[0].value.boolean_value
    assert bytes(changes[1].value.string_value) == b'xyz'
    assert unknown == ['NOT_ON_NODE']


def test_build_changes_last_line_for_a_param_wins():
    changes, _ = build_param_load_changes(['INT_A 5\n', 'INT_A 1\n', 'REAL_B 2\n', 'REAL_B 3.5\n'], PARAMS)
    assert [(c.name, c.value.real_value) for c in changes] == [('REAL_B', 3.5)]


@pytest.mark.parametrize('line', ['INT_A\n', 'INT_A 1.5\n'])
def test_build_changes_rejects_bad_lines(line):
    with pytest.raises(ValueError, match='line 1'):
        build_param_load_changes([line], PARAMS)


class FakeNode:
    def __init__(self):
        self.requests = []  # [(request, callback)]
        self.deferred = []
        self.fail_sends = False

    def request(self, payload, dest_node_id, callback, priority=None):
        if self.fail_sends:
            raise IOError('tx queue full')
        self.requests.append((payload, callback))

    def defer(self, timeout, callback):
        self.deferred.append(callback)

    def respond(self, i, name, **value):
        _, callback = self.requests[i]
        callback(SimpleNamespace(response=make_param(name, **value)))

    def echo(self, i):
        '''Answer request i as a node that applied it.'''
        request = self.requests[i][0]
        _, callback = self.requests[i]
        response = make_param(str(request.name))
        response.value = request.value
        callback(SimpleNamespace(response=response))

    def time_out(self, i=-1):
        self.requests[i][1](None)


class FakeConfig:
    '''The ConfigParams load methods, without the Qt widget around them.'''
    for _name in ('_start_param_load', '_send_next_param_set', '_send_param_set', '_on_param_set_response',
                  '_handle_param_set_response', '_finish_param_load', 'cancel_param_load',
                  'is_param_load_in_progress', 'param_as_string'):
        locals()[_name] = getattr(ConfigParams, _name)

    def __init__(self, params):
        self._node = FakeNode()
        self._target_node_id = 42
        self._params = list(params)
        self._table = Mock()
        self._load_from_file = Mock()
        self._load_in_progress = False
        self._load_generation = 0
        self._load_queue = deque()
        self._load_in_flight = {}
        self._status = Mock()

    def window(self):
        return SimpleNamespace(show_message=self._status)

    def _row_matches_name_filter(self, row):
        return True

    def last_message(self):
        args = self._status.call_args.args
        return args[0] % args[1:]


def start_load(lines):
    config = FakeConfig(PARAMS)
    changes, unknown = build_param_load_changes(lines, config._params)
    config._start_param_load(changes, unknown)
    return config


def test_load_sends_by_name_one_at_a_time():
    config = start_load(['INT_A 7\n', 'BOOL_C 1\n'])
    node = config._node

    assert len(node.requests) == 1
    request = node.requests[0][0]
    assert str(request.name) == 'INT_A' and request.value.integer_value == 7
    assert config._load_from_file.setText.call_args.args == ('Cancel Load',)

    node.echo(0)
    assert len(node.requests) == 2
    assert str(node.requests[1][0].name) == 'BOOL_C'

    node.echo(1)
    assert len(node.requests) == 2
    assert not config.is_param_load_in_progress()
    assert config._params[0].value.integer_value == 7
    assert config.last_message() == 'Param load finished: 2 of 2 params set'
    assert config._load_from_file.setText.call_args.args == ('Load From File',)


def test_load_with_deeper_pipeline(monkeypatch):
    monkeypatch.setattr(node_properties, 'PARAM_LOAD_PIPELINE_DEPTH', 2)
    config = start_load(['INT_A 7\n', 'REAL_B 2.5\n', 'BOOL_C 1\n'])
    node = config._node
    assert len(node.requests) == 2
    node.echo(1)  # answered out of order
    assert len(node.requests) == 3
    node.echo(0)
    node.echo(2)
    assert config.last_message() == 'Param load finished: 3 of 3 params set'


def test_load_retries_timeouts_then_moves_on():
    config = start_load(['INT_A 7\n', 'BOOL_C 1\n'])
    node = config._node

    for _ in range(node_properties.PARAM_LOAD_MAX_RETRIES):
        node.time_out()
        node.deferred.pop()()
        assert str(node.requests[-1][0].name) == 'INT_A'
    node.time_out()  # last retry times out too
    assert str(node.requests[-1][0].name) == 'BOOL_C'

    node.echo(-1)
    assert config.last_message() == 'Param load finished: 1 of 2 params set; timed out: INT_A'


def test_load_stops_when_node_stops_responding():
    config = start_load(['INT_A 7\n', 'REAL_B 2.5\n', 'BOOL_C 1\n', 'STR_D x\n'])
    node = config._node
    for _ in range(node_properties.PARAM_LOAD_MAX_CONSECUTIVE_TIMEOUTS):
        for _ in range(node_properties.PARAM_LOAD_MAX_RETRIES):
            node.time_out()
            node.deferred.pop()()
        node.time_out()
    assert not config.is_param_load_in_progress()
    assert 'STR_D' not in [str(r.name) for r, _ in node.requests]
    assert config.last_message().startswith('Param load stopped (node stopped responding) after 0 of 4')


def test_load_reports_values_the_node_changed():
    config = start_load(['INT_A 700\n'])
    config._node.respond(0, 'INT_A', integer_value=100)
    assert config.last_message() == 'Param load finished: 0 of 1 params set; node kept a different value for INT_A'


def test_load_reports_params_the_node_no_longer_has():
    config = start_load(['INT_A 7\n', 'BOOL_C 1\n'])
    node = config._node
    node.respond(0, '', integer_value=0)  # empty name: no such param
    node.echo(1)
    assert config.last_message() == 'Param load finished: 1 of 2 params set; not found on the node: INT_A'
    assert config._params[0] is PARAMS[0]


def test_load_reports_names_not_on_the_node():
    config = start_load(['GONE_1 1\n', 'GONE_2 2\n'])
    assert not config.is_param_load_in_progress()
    assert config.last_message() == 'No params loaded: 2 names in the file not on the node (GONE_1, GONE_2)'

    config = start_load(['INT_A 7\n', 'GONE_1 1\n'])
    config._node.echo(0)
    assert config.last_message() == \
        'Param load finished: 1 of 1 params set; 1 name in the file not on the node (GONE_1)'


def test_send_failure_mid_load_keeps_the_reason():
    config = start_load(['INT_A 7\n', 'BOOL_C 1\n'])
    node = config._node
    node.fail_sends = True
    node.echo(0)
    assert not config.is_param_load_in_progress()
    assert config.last_message().startswith('Param load stopped (could not send param set request for BOOL_C')


def test_error_handling_a_response_ends_the_load():
    config = start_load(['INT_A 7\n', 'BOOL_C 1\n'])
    config._table.set_row.side_effect = RuntimeError('wrapped C/C++ object has been deleted')
    config._node.echo(0)  # must not raise into the node's spin loop
    assert not config.is_param_load_in_progress()
    assert len(config._node.requests) == 1
    assert config.last_message().startswith('Param load stopped (internal error')


def test_cancel_ignores_later_responses_and_retries():
    config = start_load(['INT_A 7\n', 'BOOL_C 1\n'])
    node = config._node
    node.time_out()
    config.cancel_param_load()
    assert config.last_message() == 'Param load stopped (cancelled) after 0 of 2 params set'

    node.deferred.pop()()  # the pending retry
    node.echo(0)           # a late response
    assert len(node.requests) == 1
    assert config._params[0] is PARAMS[0]

    # a new load starts cleanly afterwards
    changes, _ = build_param_load_changes(['BOOL_C 1\n'], config._params)
    config._start_param_load(changes)
    node.echo(-1)
    assert config.last_message() == 'Param load finished: 1 of 1 params set'


@pytest.fixture
def qapp():
    os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
    from PyQt6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


def test_real_widget_fetch_then_load(qapp, monkeypatch):
    node = FakeNode()
    widget = ConfigParams(None, node, 42)
    status = Mock()
    monkeypatch.setattr(widget, 'window', lambda: SimpleNamespace(show_message=status))

    widget._do_reload()
    while node.requests:
        request, callback = node.requests.pop(0)
        param = PARAMS[request.index] if request.index < len(PARAMS) else make_param('')
        callback(SimpleNamespace(response=param))
    assert widget._table.rowCount() == len(PARAMS)

    changes, _ = build_param_load_changes(['REAL_B 2.5\n'], widget._params)
    widget._name_filter.setText('bool')  # hides the REAL_B row being loaded
    widget._start_param_load(changes)
    assert widget._load_from_file.text() == 'Cancel Load'
    node.echo(0)
    assert widget._table.item(1, ConfigParams.VALUE_COLUMN).text() == '2.5'
    assert [widget._table.isRowHidden(row) for row in range(len(PARAMS))] == [True, True, False, True]
    assert widget._load_from_file.text() == 'Load From File'
    assert status.call_args.args == ('%s', 'Param load finished: 1 of 1 params set')

import math
import re
import shlex
import unittest
from pathlib import Path

from jinja2 import Environment

ROOT = Path(__file__).resolve().parents[1]
HOMING = ROOT / 'macros/base/homing/homing_override.cfg'


def sections():
    text = HOMING.read_text()
    result = {}
    for part in re.split(r'(?=^\[)', text, flags=re.MULTILINE):
        match = re.match(r'\[(?:gcode_macro )?([^\]]+)\].*?\ngcode:\s*\n(.*)', part, re.DOTALL)
        if match:
            result[match.group(1).upper()] = match.group(2)
    return result


class HomingRunner:
    """Run the real templates with a minimal model of homing and motion."""

    def __init__(self, homed='xyz', y=100, *, provider=False, probe='indx_load_cell',
                 side='front', clearance=50, y_endstop=250, provider_result='home', y_offset=0,
                 enabled=True):
        self.macros = sections()
        self.y_offset = y_offset
        self.provider_result = provider_result
        self.events = []
        self.relative = False
        self.provider_state = None
        self.environment = Environment(variable_start_string='{', variable_end_string='}')
        variables = {
            'verbose': False, 'probe_type_enabled': probe, 'klippain_indx_enabled': enabled,
            'homing_zhop': 5,
            'homing_travel_speed': 100, 'homing_travel_accel': 1000,
            'sensorless_homing_enabled': False, 'sensorless_current_factor': 50,
            'x_driver': 'tmc2209', 'y_driver': 'tmc2209', 'z_driver': 'tmc2209',
            'z_drop_speed': 10, 'status_leds_control_enabled': False,
            'bed_mesh_enabled': False, 'homing_first': 'X',
            'homing_backoff_distance_xy': [-5, -5],
            'indx_dock_side': side, 'indx_x_homing_clearance_y': clearance,
            'probe_contact_z_home_mode': 'standard_g28',
        }
        config = {'printer': {'kinematics': 'corexy'},
                  'stepper_x': {'endstop_pin': 'x', 'position_endstop': 250},
                  'stepper_y': {'endstop_pin': 'y', 'position_endstop': y_endstop},
                  'stepper_z': {'endstop_pin': 'probe:z_virtual_endstop'}}
        self.printer = {'gcode_macro _USER_VARIABLES': variables,
                        'gcode': {'commands': {'_HOMING_Z_INTEGRATION': {}} if provider else {}},
                        'configfile': {'config': config,
                                       'settings': {'stepper_z': {'homing_positive_dir': False},
                                                    'stepper_y': {'position_min': 0, 'position_max': 250}}},
                        'toolhead': {'max_accel': 3000, 'homed_axes': homed,
                                     'position': {'x': 100, 'y': y, 'z': 10},
                                     'axis_minimum': {'x': 0, 'y': 0, 'z': 0},
                                     'axis_maximum': {'x': 250, 'y': 250, 'z': 250}}}

    @staticmethod
    def fail(message):
        raise ValueError(message)

    def run(self, params=None):
        self.call('HOMING_OVERRIDE', params or {})

    def call(self, name, params):
        rendered = self.environment.from_string(self.macros[name]).render(
            printer=self.printer, params=params, action_raise_error=self.fail,
            action_respond_info=lambda message: '', action_respond_error=lambda message: '')
        for line in rendered.splitlines():
            line = line.split('#', 1)[0].strip()
            if line:
                self.execute(line)

    def execute(self, line):
        tokens = shlex.split(line)
        command = tokens[0].upper()
        args = {}
        for token in tokens[1:]:
            if '=' in token:
                key, value = token.split('=', 1)
                args[key.upper()] = value
            elif token[0].upper() in 'XYZF' and len(token) > 1:
                args[token[0].upper()] = token[1:]
            else:
                args[token.upper()] = ''
        th = self.printer['toolhead']
        if command == '_HOMING_Z_INTEGRATION':
            self.provider_state = th['homed_axes']
            self.events.append(('provider', self.provider_state))
            if self.provider_result == 'error':
                raise ValueError('provider failed')
            if self.provider_result == 'home':
                th['homed_axes'] = ''.join(a for a in 'xyz' if a in th['homed_axes'] + 'z')
        elif command in self.macros:
            self.call(command, args)
        elif command == 'G28':
            for axis in 'XYZ':
                if axis in args:
                    self.events.append(('home', axis))
                    th['homed_axes'] = ''.join(a for a in 'xyz' if a in th['homed_axes'] + axis.lower())
                    cfg = self.printer['configfile']['config'].get('stepper_' + axis.lower(), {})
                    if 'position_endstop' in cfg:
                        th['position'][axis.lower()] = cfg['position_endstop']
        elif command in ('G0', 'G1'):
            for axis in 'XYZ':
                if axis in args:
                    old = th['position'][axis.lower()]
                    offset = self.y_offset if axis == 'Y' else 0
                    value = float(args[axis]) + (old if self.relative else offset)
                    th['position'][axis.lower()] = value
                    self.events.append(('move', axis, value))
        elif command == 'SET_KINEMATIC_POSITION':
            for axis in 'XYZ':
                if axis in args:
                    th['position'][axis.lower()] = float(args[axis])
            setting = args.get('SET_HOMED', 'XYZ').lower()
            clearing = args.get('CLEAR_HOMED', args.get('CLEAR', '')).lower()
            th['homed_axes'] = ''.join(a for a in 'xyz' if (a in th['homed_axes'] or a in setting) and a not in clearing)
        elif command == 'G90':
            self.relative = False
        elif command == 'G91':
            self.relative = True
        elif command in ('M400', 'SET_VELOCITY_LIMIT', 'ACTIVATE_PROBE', 'DEACTIVATE_PROBE',
                         '_HOMING_VARIABLES', 'BED_MESH_CLEAR', 'BED_MESH_PROFILE'):
            self.events.append(('command', command))
        else:
            raise AssertionError('unsupported command: ' + line)


class HomingIntegrationTest(unittest.TestCase):
    def test_missing_provider_rejects_z_before_motion(self):
        for params in ({}, {'Z': '0'}):
            with self.subTest(params=params):
                runner = HomingRunner(homed='')
                with self.assertRaises(ValueError):
                    runner.run(params)
                self.assertEqual([], runner.events)

    def test_full_home_runs_y_then_x_then_provider(self):
        runner = HomingRunner(homed='', provider=True)
        runner.run()
        stages = [event[1] if event[0] == 'home' else event[0]
                  for event in runner.events if event[0] in ('home', 'provider')]
        self.assertEqual(['Y', 'X', 'provider'], stages)

    def test_implicit_x_preflight_rejects_bad_clearance_before_motion(self):
        runner = HomingRunner(homed='', provider=True, clearance=None)
        with self.assertRaises(ValueError):
            runner.run({'Z': '0'})
        self.assertEqual([], runner.events)

    def test_xy_requests_work_without_provider(self):
        for params in ({'X': '0'}, {'Y': '0'}, {'X': '0', 'Y': '0'}):
            with self.subTest(params=params):
                runner = HomingRunner()
                runner.run(params)
                self.assertTrue(any(event[0] == 'home' for event in runner.events))

    def test_other_probes_do_not_require_provider(self):
        runner = HomingRunner(probe='vorontap', enabled=False)
        runner.run({'Z': '0'})
        self.assertIn(('home', 'Z'), runner.events)

    def test_load_cell_alone_does_not_enable_toolchanger_homing(self):
        runner = HomingRunner(probe='indx_load_cell', enabled=False)
        runner.run({'Z': '0'})
        self.assertIn(('home', 'Z'), runner.events)

    def test_feature_requires_provider_with_other_probe(self):
        runner = HomingRunner(probe='vorontap', enabled=True)
        with self.assertRaises(ValueError):
            runner.run({'Z': '0'})
        self.assertEqual([], runner.events)

    def test_feature_orders_xy_with_other_probe(self):
        runner = HomingRunner(homed='xz', probe='vorontap', enabled=True)
        runner.run({'X': '0'})
        self.assertEqual(['Y', 'X'], [event[1] for event in runner.events if event[0] == 'home'])

    def test_z_request_homes_only_missing_xy(self):
        for homed, expected in (('', ['Y', 'X']), ('x', ['Y']), ('y', ['X']), ('xy', [])):
            with self.subTest(homed=homed):
                runner = HomingRunner(homed=homed, provider=True)
                runner.run({'Z': '0'})
                self.assertEqual(expected, [event[1] for event in runner.events if event[0] == 'home'])

    def test_x_homes_y_first_when_y_is_unknown(self):
        runner = HomingRunner(homed='xz')
        runner.run({'X': '0'})
        self.assertEqual(['Y', 'X'], [event[1] for event in runner.events if event[0] == 'home'])

    def test_clearance_is_conditional_on_dock_side(self):
        for side, y, should_move in (('front', 20, True), ('front', 50, False), ('front', 80, False),
                                     ('rear', 80, True), ('rear', 50, False), ('rear', 20, False)):
            with self.subTest(side=side, y=y):
                runner = HomingRunner(homed='xyz', y=y, side=side, clearance=50)
                runner.run({'X': '0'})
                self.assertEqual(should_move, ('move', 'Y', 50.0) in runner.events)

    def test_clearance_uses_machine_coordinates_with_gcode_offset(self):
        runner = HomingRunner(homed='xyz', y=80, side='rear', clearance=50, y_offset=20)
        runner.run({'X': '0'})
        self.assertEqual(50, runner.printer['toolhead']['position']['y'])

    def test_clearance_uses_y_after_homing_and_backoff(self):
        runner = HomingRunner(homed='xz', y=20, side='front', clearance=50, y_endstop=250)
        runner.run({'X': '0'})
        self.assertIn(('home', 'Y'), runner.events)
        self.assertNotIn(('move', 'Y', 50.0), runner.events)

    def test_invalid_clearance_stops_x_before_motion(self):
        for side, clearance in (('', 50), ('middle', 50), ('low', 50), ('high', 50),
                                ('front', None), ('rear', math.nan), ('front', math.inf),
                                ('front', -1), ('rear', 251)):
            with self.subTest(side=side, clearance=clearance):
                runner = HomingRunner(side=side, clearance=clearance)
                with self.assertRaises(ValueError):
                    runner.run({'X': '0'})
                self.assertEqual([], runner.events)

    def test_y_only_does_not_require_clearance(self):
        runner = HomingRunner(side='', clearance=None)
        runner.run({'Y': '0'})
        self.assertIn(('home', 'Y'), runner.events)

    def test_provider_owns_z_home_after_xy(self):
        runner = HomingRunner(homed='', provider=True)
        runner.run({'Z': '0'})
        self.assertEqual(['Y', 'X'], [event[1] for event in runner.events if event[0] == 'home'])
        self.assertEqual('xy', runner.provider_state)
        self.assertIn('z', runner.printer['toolhead']['homed_axes'])

    def test_provider_failure_leaves_no_provisional_homing(self):
        runner = HomingRunner(homed='', provider=True, provider_result='error')
        with self.assertRaises(ValueError):
            runner.run({'Z': '0'})
        self.assertEqual('xy', runner.printer['toolhead']['homed_axes'])
        self.assertEqual('provider', runner.events[-1][0])

    def test_provider_can_use_previously_homed_z(self):
        runner = HomingRunner(homed='xyz', provider=True, provider_result='unchanged')
        runner.run({'Z': '0'})
        self.assertEqual('xyz', runner.provider_state)

    def test_provider_must_leave_z_homed(self):
        runner = HomingRunner(homed='xy', provider=True, provider_result='unchanged')
        with self.assertRaises(ValueError):
            runner.run({'Z': '0'})
        self.assertNotIn('z', runner.printer['toolhead']['homed_axes'])


if __name__ == '__main__':
    unittest.main()

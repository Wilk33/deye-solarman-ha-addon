from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path


ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"packages"))
sys.path.insert(0,str(ROOT/"apps/haos-alarm/src"))

from haos_alarm.gpio import GpioOutput
from haos_alarm.models import AlarmLevel
from haos_alarm.models import MonitorDefinition
from haos_alarm.models import aggregate_level
from haos_alarm.mqtt import discovery_messages


class AlarmModelTests(unittest.TestCase):
	def test_monitor_with_empty_thresholds_is_registered_but_disabled(self) -> None:
		monitor=MonitorDefinition.from_dict({
			"entity_id":"sensor.test",
			"name":"Test",
			"alarm_low":"",
			"warning_low":None,
			"warning_high":" ",
			"alarm_high":"",
		})

		self.assertFalse(monitor.enabled)
		self.assertEqual(monitor.evaluate(42),AlarmLevel.DISABLED)

	def test_monitor_evaluates_all_four_optional_thresholds(self) -> None:
		monitor=MonitorDefinition.from_dict({
			"entity_id":"sensor.temperature",
			"name":"Temperatura",
			"alarm_low":"5",
			"warning_low":"10",
			"warning_high":"70",
			"alarm_high":"85",
		})

		cases=(
			(4.9,AlarmLevel.ALARM_LOW),
			(5,AlarmLevel.ALARM_LOW),
			(9,AlarmLevel.WARNING_LOW),
			(10,AlarmLevel.WARNING_LOW),
			(11,AlarmLevel.OK),
			(69,AlarmLevel.OK),
			(70,AlarmLevel.WARNING_HIGH),
			(84,AlarmLevel.WARNING_HIGH),
			(85,AlarmLevel.ALARM_HIGH),
		)
		for value,expected in cases:
			with self.subTest(value=value):
				self.assertEqual(monitor.evaluate(value),expected)

	def test_alarm_has_priority_when_levels_are_aggregated(self) -> None:
		self.assertEqual(
			aggregate_level([AlarmLevel.OK,AlarmLevel.WARNING_HIGH,AlarmLevel.ALARM_LOW]),
			AlarmLevel.ALARM_LOW,
		)
		self.assertEqual(
			aggregate_level([AlarmLevel.DISABLED,AlarmLevel.WARNING_LOW]),
			AlarmLevel.WARNING_LOW,
		)
		self.assertEqual(
			aggregate_level([AlarmLevel.OK,AlarmLevel.UNAVAILABLE]),
			AlarmLevel.UNAVAILABLE,
		)

	def test_invalid_threshold_order_is_rejected(self) -> None:
		with self.assertRaisesRegex(ValueError,"alarm_low"):
			MonitorDefinition.from_dict({
				"entity_id":"sensor.temperature",
				"alarm_low":"15",
				"warning_low":"10",
				"warning_high":"70",
				"alarm_high":"85",
			})


	def test_acknowledged_high_alarm_rearms_below_warning_hysteresis(self) -> None:
		monitor=MonitorDefinition.from_dict({
			"entity_id":"sensor.temperature",
			"warning_high":"50",
			"alarm_high":"60",
			"hysteresis":"5",
		})

		self.assertEqual(monitor.rearm_threshold(AlarmLevel.ALARM_HIGH),45)
		self.assertFalse(monitor.should_rearm(AlarmLevel.ALARM_HIGH,46))
		self.assertTrue(monitor.should_rearm(AlarmLevel.ALARM_HIGH,45))

	def test_acknowledged_low_alarm_rearms_above_warning_hysteresis(self) -> None:
		monitor=MonitorDefinition.from_dict({
			"entity_id":"sensor.temperature",
			"alarm_low":"10",
			"warning_low":"20",
			"hysteresis":"3",
		})

		self.assertEqual(monitor.rearm_threshold(AlarmLevel.ALARM_LOW),23)
		self.assertFalse(monitor.should_rearm(AlarmLevel.ALARM_LOW,22))
		self.assertTrue(monitor.should_rearm(AlarmLevel.ALARM_LOW,23))

	def test_negative_hysteresis_is_rejected(self) -> None:
		with self.assertRaisesRegex(ValueError,"Histereza"):
			MonitorDefinition.from_dict({
				"entity_id":"sensor.temperature",
				"warning_high":"50",
				"alarm_high":"60",
				"hysteresis":"-1",
			})

class AlarmMqttTests(unittest.TestCase):
	def test_discovery_contains_test_number_with_fixed_range_and_topics(self) -> None:
		messages=discovery_messages("homeassistant","haos_alarm","Alarm")

		self.assertEqual([message.component for message in messages],["button","sensor","number"])
		self.assertEqual([message.object_id for message in messages],["acknowledge","state","test_value"])
		self.assertEqual(messages[0].payload["default_entity_id"],"button.haos_alarm_acknowledge")
		self.assertEqual(messages[1].payload["default_entity_id"],"sensor.haos_alarm_state")
		self.assertEqual(messages[2].payload["default_entity_id"],"number.haos_alarm_test_value")
		self.assertEqual(messages[2].payload["min"],-30)
		self.assertEqual(messages[2].payload["max"],30)
		self.assertEqual(messages[2].payload["step"],1)
		self.assertEqual(messages[2].payload["command_topic"],"haos_alarm/command/test_value")
		self.assertEqual(messages[2].payload["state_topic"],"haos_alarm/state/test_value")
		encoded="\n".join(json.dumps(message.payload) for message in messages)
		self.assertNotIn("temperature",encoded)
		self.assertIn("command/acknowledge",encoded)
		self.assertNotIn("command/enabled",encoded)
		self.assertNotIn("state/enabled",encoded)
		self.assertIn("state/state",encoded)


class AlarmGpioTests(unittest.TestCase):
	def test_gpio_finds_raspberry_pi_5_rp1_chip_and_returns_to_safe_state(self) -> None:
		with tempfile.TemporaryDirectory() as directory:
			root=Path(directory)
			chip=root/"gpiochip571"
			chip.mkdir()
			(chip/"label").write_text("pinctrl-rp1\n",encoding="utf-8")
			(chip/"base").write_text("571\n",encoding="utf-8")
			(root/"export").write_text("",encoding="utf-8")
			(root/"unexport").write_text("",encoding="utf-8")

			output=GpioOutput(17,active_high=True,sysfs_root=root)
			self.assertEqual(output.global_number,588)

			line=root/"gpio588"
			line.mkdir()
			(line/"direction").write_text("in",encoding="utf-8")
			(line/"value").write_text("0",encoding="utf-8")
			output.initialize(export=False)
			output.set_active(True)
			self.assertEqual((line/"value").read_text(encoding="utf-8"),"1")
			output.close()
			self.assertEqual((line/"value").read_text(encoding="utf-8"),"0")

class FakeHomeAssistant:
	def __init__(self,states: dict[str,str]) -> None:
		self.states=states
		self.reads=[]
		self.persistent=[]
		self.notifications=[]

	def get_state(self,entity_id: str) -> dict:
		self.reads.append(entity_id)
		return {"state":self.states[entity_id],"attributes":{"unit_of_measurement":"°C"}}

	def persistent_notification(self,title: str,message: str,notification_id: str) -> None:
		self.persistent.append((title,message,notification_id))

	def dismiss_persistent_notification(self,notification_id: str) -> None:
		return None

	def send_notification(self,target: str,title: str,message: str) -> None:
		self.notifications.append((target,title,message))


class FakePublisher:
	def __init__(self) -> None:
		self.messages=[]

	def publish(self,topic: str,payload,retain: bool=True) -> None:
		self.messages.append((topic,payload,retain))


class FakeOutput:
	def __init__(self) -> None:
		self.active=[]

	def set_active(self,active: bool) -> None:
		self.active.append(active)

	def close(self) -> None:
		return None


class AlarmRuntimeTests(unittest.TestCase):
	def test_missing_sensor_does_not_hide_healthy_sensor_or_repeat_warning(self) -> None:
		from haos_alarm.runtime import AlarmApp
		ha=FakeHomeAssistant({"sensor.bad":"unavailable","sensor.good":"30"})
		mqtt=FakePublisher()
		app=AlarmApp({"monitored_entities":[
			{"entity_id":"sensor.bad","alarm_high":"60"},
			{"entity_id":"sensor.good","alarm_high":"60"},
		]},ha,mqtt,FakeOutput())
		with self.assertLogs("haos_alarm.runtime",level="WARNING") as logs:
			app.poll_once()
			app.poll_once()
		self.assertEqual(len(logs.output),1)
		self.assertEqual(app.state,"ok")
		self.assertEqual(app.levels['sensor.bad'],AlarmLevel.UNAVAILABLE)
		attributes=next(payload for topic,payload,retain in reversed(mqtt.messages) if topic.endswith('/attributes'))
		self.assertEqual(attributes['unavailable_entities'],['sensor.bad'])
		self.assertEqual(attributes['available_monitors'],1)

	def test_read_failure_is_isolated_and_other_sensor_can_alarm(self) -> None:
		from haos_alarm.runtime import AlarmApp
		for failure in (KeyError('missing'),OSError('HTTP 404'),RuntimeError('malformed HA state')):
			with self.subTest(failure=failure):
				ha=FakeHomeAssistant({'sensor.good':'70'})
				read=ha.get_state
				def get_state(entity_id):
					if entity_id == 'sensor.bad':
						raise failure
					return read(entity_id)
				ha.get_state=get_state
				output=FakeOutput()
				app=AlarmApp({'monitored_entities':[
					{'entity_id':'sensor.bad','alarm_high':'60'},
					{'entity_id':'sensor.good','alarm_high':'60'},
				]},ha,FakePublisher(),output)
				app.poll_once()
				self.assertEqual(app.state,'alarm')
				self.assertEqual(output.active,[True])

	def test_invalid_values_recover_without_restart(self) -> None:
		from haos_alarm.runtime import AlarmApp
		for value in ('unknown','unavailable','',None,'NaN','inf','bad'):
			with self.subTest(value=value):
				ha=FakeHomeAssistant({'sensor.test':value})
				app=AlarmApp({'monitored_entities':[{'entity_id':'sensor.test','warning_high':'50','alarm_high':'60'}]},ha,FakePublisher(),FakeOutput())
				app.poll_once()
				self.assertEqual(app.state,'ok')
				ha.states['sensor.test']='55'
				with self.assertLogs('haos_alarm.runtime',level='INFO') as logs:
					app.poll_once()
				self.assertEqual(app.state,'warning')
				self.assertTrue(any('Przywrócono odczyt' in line for line in logs.output))

	def test_bad_sensor_does_not_disable_test_slider(self) -> None:
		from haos_alarm.runtime import AlarmApp
		app=AlarmApp({'monitored_entities':[{'entity_id':'sensor.missing','alarm_high':'60'}]},FakeHomeAssistant({}),FakePublisher(),FakeOutput())
		app.poll_once()
		app.set_test_value(20)
		self.assertEqual(app.state,'alarm')

	def test_missing_value_does_not_rearm_acknowledged_sensor(self) -> None:
		from haos_alarm.runtime import AlarmApp
		ha=FakeHomeAssistant({'sensor.test':'65'})
		app=AlarmApp({'monitored_entities':[{'entity_id':'sensor.test','warning_high':'50','alarm_high':'60','hysteresis':'5'}]},ha,FakePublisher(),FakeOutput())
		app.poll_once()
		app.acknowledge_active_alarms()
		ha.states['sensor.test']='unavailable'
		app.poll_once()
		ha.states['sensor.test']='65'
		app.poll_once()
		self.assertEqual(app.state,'acknowledged')
		self.assertEqual(app.acknowledged_levels['sensor.test'],AlarmLevel.ALARM_HIGH)
	def test_poll_skips_thresholdless_entry_and_notifies_only_on_transition(self) -> None:
		from haos_alarm.runtime import AlarmApp

		options={
			"monitored_entities":[
				{"entity_id":"sensor.hot","name":"Gorący","warning_high":"70","alarm_high":"85"},
				{"entity_id":"sensor.registered","name":"Tylko zapis"},
			],
			"notification_targets":["notify.mobile_app_phone"],
			"mqtt_base_topic":"haos_alarm",
		}
		ha=FakeHomeAssistant({"sensor.hot":"90"})
		mqtt=FakePublisher()
		output=FakeOutput()
		app=AlarmApp(options,ha,mqtt,output)

		app.poll_once()
		app.poll_once()

		self.assertEqual(ha.reads,["sensor.hot","sensor.hot"])
		self.assertEqual(len(ha.persistent),1)
		self.assertEqual(len(ha.notifications),1)
		self.assertEqual(output.active,[True])
		self.assertEqual(app.state,"alarm")

	def test_notification_targets_are_checked_as_home_assistant_entities(self) -> None:
		from haos_alarm.runtime import AlarmApp

		options={
			"monitored_entities":[],
			"notification_targets":["notify.phone","notify.mobile_app_missing"],
			"mqtt_base_topic":"haos_alarm",
		}
		ha=FakeHomeAssistant({"notify.phone":"2026-10-19T12:00:00+00:00"})
		app=AlarmApp(options,ha,FakePublisher(),FakeOutput())

		with self.assertLogs("haos_alarm.runtime",level="ERROR") as logs:
			invalid=app.validate_notification_targets()

		self.assertEqual(invalid,["notify.mobile_app_missing"])
		self.assertEqual(ha.reads,["notify.phone","notify.mobile_app_missing"])
		self.assertIn("notify.mobile_app_missing",logs.output[0])

	def test_test_value_uses_fixed_thresholds_and_alarm_path(self) -> None:
		from haos_alarm.runtime import AlarmApp

		options={
			"monitored_entities":[],
			"notification_targets":["notify.phone"],
			"mqtt_base_topic":"haos_alarm",
			"notify_recovery":True,
		}
		ha=FakeHomeAssistant({})
		mqtt=FakePublisher()
		output=FakeOutput()
		app=AlarmApp(options,ha,mqtt,output)

		app.set_test_value(10)
		self.assertEqual(app.state,"warning")
		self.assertEqual(len(ha.notifications),1)
		self.assertEqual(output.active,[])

		app.set_test_value(20)
		self.assertEqual(app.state,"alarm")
		self.assertEqual(len(ha.notifications),2)
		self.assertEqual(output.active,[True])

		app.acknowledge_active_alarms()
		app.set_test_value(6)
		self.assertEqual(app.state,"acknowledged")
		self.assertEqual(output.active,[True,False])

		app.set_test_value(5)
		self.assertEqual(app.state,"ok")
		self.assertEqual(len(ha.notifications),3)
		self.assertIn(("haos_alarm/state/test_value",5,True),mqtt.messages)

		app.set_test_value(-10)
		self.assertEqual(app.state,"warning")
		app.set_test_value(-20)
		self.assertEqual(app.state,"alarm")
		self.assertEqual(output.active,[True,False,True])

		app.acknowledge_active_alarms()
		app.set_test_value(-6)
		self.assertEqual(app.state,"acknowledged")
		app.set_test_value(-5)
		self.assertEqual(app.state,"ok")
		self.assertEqual(len(ha.notifications),6)

	def test_non_finite_sensor_value_is_unavailable(self) -> None:
		from haos_alarm.runtime import AlarmApp

		options={
			"monitored_entities":[{"entity_id":"sensor.hot","alarm_high":"85"}],
			"notification_targets":[],
			"mqtt_base_topic":"haos_alarm",
		}
		app=AlarmApp(options,FakeHomeAssistant({"sensor.hot":"nan"}),FakePublisher(),FakeOutput())

		app.poll_once()

		self.assertEqual(app.levels['sensor.hot'],AlarmLevel.UNAVAILABLE)
		self.assertEqual(app.state,"ok")

	def test_acknowledged_sensor_stays_silent_until_rearm_threshold(self) -> None:
		from haos_alarm.runtime import AlarmApp

		options={
			"monitored_entities":[{
				"entity_id":"sensor.hot",
				"warning_high":"50",
				"alarm_high":"60",
				"hysteresis":"5",
			}],
			"notification_targets":[],
			"mqtt_base_topic":"haos_alarm",
		}
		ha=FakeHomeAssistant({"sensor.hot":"30"})
		output=FakeOutput()
		app=AlarmApp(options,ha,FakePublisher(),output)
		app.poll_once()

		ha.states["sensor.hot"]="63"
		app.poll_once()
		self.assertEqual(output.active,[True])
		self.assertEqual(app.state,"alarm")

		app.acknowledge_active_alarms()
		self.assertEqual(output.active,[True,False])
		self.assertEqual(app.state,"acknowledged")

		app.poll_once()
		self.assertEqual(output.active,[True,False])
		self.assertEqual(app.state,"acknowledged")

		ha.states["sensor.hot"]="46"
		app.poll_once()
		self.assertEqual(output.active,[True,False])
		self.assertEqual(app.state,"acknowledged")

		ha.states["sensor.hot"]="45"
		app.poll_once()
		self.assertEqual(app.state,"ok")

		ha.states["sensor.hot"]="63"
		app.poll_once()
		self.assertEqual(output.active,[True,False,True])
		self.assertEqual(app.state,"alarm")

	def test_other_sensor_can_activate_alarm_while_first_is_acknowledged(self) -> None:
		from haos_alarm.runtime import AlarmApp

		options={
			"monitored_entities":[
				{
					"entity_id":"sensor.first",
					"warning_high":"50",
					"alarm_high":"60",
					"hysteresis":"5",
				},
				{
					"entity_id":"sensor.second",
					"warning_high":"50",
					"alarm_high":"60",
					"hysteresis":"5",
				},
			],
			"notification_targets":[],
			"mqtt_base_topic":"haos_alarm",
		}
		ha=FakeHomeAssistant({"sensor.first":"63","sensor.second":"30"})
		output=FakeOutput()
		app=AlarmApp(options,ha,FakePublisher(),output)
		app.poll_once()
		app.acknowledge_active_alarms()

		ha.states["sensor.second"]="63"
		app.poll_once()

		self.assertEqual(output.active,[True,False,True])
		self.assertEqual(app.state,"alarm")
		self.assertEqual(app.acknowledged_levels["sensor.first"],AlarmLevel.ALARM_HIGH)
		self.assertIsNone(app.acknowledged_levels["sensor.second"])

	def test_one_acknowledgement_silences_all_current_alarm_sensors(self) -> None:
		from haos_alarm.runtime import AlarmApp

		options={
			"monitored_entities":[
				{"entity_id":"sensor.first","warning_high":"50","alarm_high":"60","hysteresis":"5"},
				{"entity_id":"sensor.second","warning_high":"50","alarm_high":"60","hysteresis":"5"},
			],
			"notification_targets":[],
			"mqtt_base_topic":"haos_alarm",
		}
		output=FakeOutput()
		app=AlarmApp(
			options,
			FakeHomeAssistant({"sensor.first":"63","sensor.second":"70"}),
			FakePublisher(),
			output,
		)
		app.poll_once()

		acknowledged=app.acknowledge_active_alarms()

		self.assertEqual(acknowledged,2)
		self.assertEqual(output.active,[True,False])
		self.assertEqual(app.state,"acknowledged")

class AlarmCommandTests(unittest.TestCase):
	def test_test_number_command_drives_alarm_and_rejects_retained_messages(self) -> None:
		from haos_alarm.__main__ import handle_command
		from haos_alarm.runtime import AlarmApp

		app=AlarmApp(
			{"monitored_entities":[],"notification_targets":[],"mqtt_base_topic":"haos_alarm"},
			FakeHomeAssistant({}),
			FakePublisher(),
			FakeOutput(),
		)

		handle_command(app,"haos_alarm","haos_alarm/command/test_value","20",True)
		self.assertEqual(app.state,"initializing")

		handle_command(app,"haos_alarm","haos_alarm/command/test_value","20",False)
		self.assertEqual(app.state,"alarm")
		self.assertEqual(app.values["number.haos_alarm_test_value"],20)

		with self.assertLogs("haos_alarm.__main__",level="WARNING") as logs:
			handle_command(app,"haos_alarm","haos_alarm/command/test_value","31",False)
		self.assertIn("od -30 do 30",logs.output[0])
		self.assertEqual(app.values["number.haos_alarm_test_value"],20)

if __name__ == "__main__":
	unittest.main()

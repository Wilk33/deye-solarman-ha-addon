from __future__ import annotations

import asyncio
import sqlite3
import sys
import time
import unittest
from contextlib import closing
from datetime import datetime,timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from aiohttp import ClientSession,web
from aiohttp.test_utils import TestServer


ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/"cc2-notifications"))
from cc2_notify import runtime
from cc2_notify.model import Config,Reading
from cc2_notify.monitor import HA_NOTIFICATION,Monitor


FIELDS={field:f"sensor.cc2_{field}" for field in (
	"print_status","task_id","file_name","bed_temperature","target_bed_temperature","print_error","print_error_reason",
	"percent_complete","current_layer","total_layers",
)}
CONFIG=Config.from_options({**FIELDS,"notification_targets":["notify.mobile_app_test"]})
FANS=("fan.drukarka_3d_cc2_auxiliary_fan","fan.drukarka_3d_cc2_enclosure_fan")
NOW=1_800_000_000


def fan_config(**options):
	return Config.from_options({
		**FIELDS,"post_print_cooling":True,"cooling_fans":list(FANS),
		"notification_targets":["notify.mobile_app_test"],**options,
	})


FAN_CONFIG=fan_config()


def reading(at,status="printing",bed="60",target="60",task="job-1",reason="ok",error="none",
            progress="10",layer="3",total="30",file_name="test.gcode"):
	timestamp=datetime.fromtimestamp(at,timezone.utc).isoformat()
	values=(status,task,file_name,bed,target,error,reason,progress,layer,total)
	return Reading({
		entity:{"entity_id":entity,"state":state,"last_changed":timestamp,"last_updated":timestamp}
		for entity,state in zip(FIELDS.values(),values,strict=True)
	},CONFIG)


def fan_reading(at,*,speeds=(0,0),config=FAN_CONFIG,**kwargs):
	snapshot=reading(at,**kwargs)
	stamp=datetime.fromtimestamp(at,timezone.utc).isoformat()
	for entity_id,speed in zip(FANS,speeds,strict=True):
		state="unavailable" if speed is None else "on" if speed else "off"
		snapshot.states[entity_id]={
			"entity_id":entity_id,"state":state,"attributes":{"percentage":speed},
			"last_changed":stamp,"last_updated":stamp,
		}
	return Reading(snapshot.states,config)


class Cc2MonitorTests(unittest.TestCase):
	def setUp(self):
		self.temp=TemporaryDirectory()
		self.addCleanup(self.temp.cleanup)
		self.path=Path(self.temp.name)/"test.sqlite3"
		self.open_monitor()

	def open_monitor(self):
		self.monitor=Monitor(self.path,CONFIG)
		self.addCleanup(self.monitor.close)

	def kinds(self):
		return [row["kind"] for row in self.monitor.db.execute("SELECT kind FROM outbox GROUP BY tag ORDER BY MIN(id)")]

	def targets(self,kind):
		return {
			row["target"] for row in self.monitor.db.execute("SELECT target FROM outbox WHERE kind=?",(kind,))
		}

	def test_short_gap_preserves_job_and_rejects_missing_temperature(self):
		self.monitor.update(reading(NOW),NOW)
		self.monitor.update(reading(NOW+1,status="unavailable"),NOW+1)
		self.monitor.update(None,NOW+120)
		self.assertEqual(self.kinds(),[])
		self.monitor.update(reading(NOW+181,status="complete",bed="unknown",target="0"),NOW+181)
		self.assertEqual(self.kinds(),["complete"])
		self.monitor.update(reading(NOW+184,status="idle",bed="29",target="0"),NOW+184)
		self.monitor.update(reading(NOW+185,status="idle",bed="29",target="0"),NOW+185)
		self.assertEqual(self.kinds(),["complete","cooling"])

	def test_frozen_valid_values_and_outage_debounce(self):
		frozen=reading(NOW)
		self.monitor.update(frozen,NOW)
		self.monitor.update(frozen,NOW+121)
		self.monitor.update(frozen,NOW+420)
		self.assertEqual(self.kinds(),[])
		self.monitor.update(frozen,NOW+421)
		self.monitor.update(frozen,NOW+465)
		self.assertEqual(self.kinds(),["offline"])
		self.monitor.update(reading(NOW+470,status="complete",target="0"),NOW+470)
		self.assertEqual(self.kinds(),["offline","recovery","complete"])
		for kind in self.kinds():
			self.assertEqual(self.targets(kind),{HA_NOTIFICATION})

	def test_power_off_at_idle_or_after_completed_print_is_silent(self):
		self.monitor.update(reading(NOW,status="idle",target="0"),NOW)
		self.monitor.update(reading(NOW+1,status="unavailable"),NOW+1)
		self.monitor.update(None,NOW+360)
		self.monitor.update(reading(NOW+361,status="idle",target="0"),NOW+361)
		self.assertEqual(self.kinds(),[])
		self.monitor.update(reading(NOW+400),NOW+400)
		self.monitor.update(reading(NOW+420,status="complete",bed="45",target="0"),NOW+420)
		self.monitor.update(reading(NOW+421,status="idle",bed="45",target="0"),NOW+421)
		self.monitor.update(reading(NOW+430,status="unavailable"),NOW+430)
		self.monitor.update(None,NOW+800)
		self.monitor.update(reading(NOW+801,status="idle",bed="28",target="0"),NOW+801)
		self.assertEqual(self.kinds(),["complete","cooling"])

	def test_loss_during_preparation_or_pause_is_silent(self):
		for offset,status in enumerate(("preheating","leveling","paused")):
			with self.subTest(status=status):
				start=NOW+offset*500
				self.monitor.update(reading(start),start)
				self.monitor.update(reading(start+1,status=status),start+1)
				self.monitor.update(reading(start+2,status="unavailable"),start+2)
				self.monitor.update(None,start+400)
				self.monitor.update(reading(start+401,status=status),start+401)
				self.assertEqual(self.kinds(),[])

	def test_printing_loss_survives_restart_and_reports_recovery_once(self):
		self.monitor.update(reading(NOW),NOW)
		self.monitor.update(reading(NOW+1,status="unavailable"),NOW+1)
		self.monitor.update(None,NOW+300)
		self.assertEqual(self.kinds(),[])
		self.monitor.close()
		self.open_monitor()
		self.monitor.update(None,NOW+301)
		self.assertEqual(self.kinds(),["offline"])
		self.monitor.update(None,NOW+360)
		self.monitor.update(reading(NOW+361,status="leveling"),NOW+361)
		self.monitor.update(reading(NOW+362,status="printing"),NOW+362)
		self.assertEqual(self.kinds(),["offline","recovery"])
		for kind in self.kinds():
			self.assertEqual(self.targets(kind),{HA_NOTIFICATION})

	def test_websocket_idle_then_unavailable_between_scans_is_silent(self):
		initial=reading(NOW)
		self.monitor.update(initial,NOW)
		client=runtime.HomeAssistant(CONFIG,self.monitor,"test-token")
		entity=FIELDS["print_status"]
		for offset,status in ((1,"idle"),(2,"unavailable")):
			client._apply(initial.states,{
				"entity_id":entity,
				"old_state":initial.states[entity],
				"new_state":reading(NOW+offset,status=status).states[entity],
			},NOW+offset)
		self.monitor.update(initial,NOW+3)
		self.monitor.update(None,NOW+350)
		self.assertEqual(self.kinds(),[])

	def test_stale_bed_value_is_blocked_after_a_gap(self):
		self.monitor.update(reading(NOW),NOW)
		self.monitor.update(reading(NOW+1,status="complete",bed="42",target="0"),NOW+1)
		self.monitor.update(None,NOW+10)
		snapshot=reading(NOW+190,status="idle",bed="29",target="0")
		previous=reading(NOW+8,status="idle",bed="29",target="0")
		snapshot.states[FIELDS["bed_temperature"]]=previous.state("bed_temperature")
		self.monitor.update(snapshot,NOW+190)
		self.assertEqual(self.kinds(),["complete"])
		self.monitor.update(reading(NOW+192,status="idle",bed="28",target="0"),NOW+192)
		self.assertEqual(self.kinds(),["complete","cooling"])

	def test_startup_snapshot_without_known_job_never_announces_completion(self):
		self.monitor.update(reading(NOW,status="complete",bed="25",target="0"),NOW)
		self.assertEqual(self.kinds(),[])

	def test_websocket_preserves_complete_that_immediately_changes_to_idle(self):
		initial=reading(NOW,bed="28",target="0")
		self.monitor.update(initial,NOW)
		client=runtime.HomeAssistant(CONFIG,self.monitor,"test-token")
		entity=FIELDS["print_status"]
		for offset,status in ((1,"complete"),(2,"idle")):
			client._apply(initial.states,{
				"entity_id":entity,
				"old_state":initial.states[entity],
				"new_state":reading(NOW+offset,status=status).states[entity],
			},NOW+offset)
		self.monitor.update(initial,NOW+2)
		self.assertEqual(self.kinds(),["complete","cooling"])

	def test_same_file_can_complete_again_after_observed_second_start(self):
		for offset,status in enumerate(("printing","complete","idle","preheating","printing","complete")):
			self.monitor.update(reading(NOW+offset,status=status,task="cc2_same_file"),NOW+offset)
		self.assertEqual(self.kinds(),["complete","complete"])

	def test_cancel_and_restart_cooling(self):
		self.monitor.update(reading(NOW),NOW)
		self.monitor.update(reading(NOW+1,status="stopping"),NOW+1)
		self.monitor.update(reading(NOW+2,status="complete",bed="25",target="0"),NOW+2)
		self.assertEqual(self.kinds(),[])
		self.monitor.update(reading(NOW+3,task="job-2"),NOW+3)
		self.monitor.update(reading(NOW+4,status="complete",task="job-2",target="0"),NOW+4)
		self.monitor.close()
		self.open_monitor()
		self.monitor.update(reading(NOW+5,status="idle",task="job-2",bed="30",target="60"),NOW+5)
		self.assertEqual(self.kinds(),["complete"])
		self.monitor.update(reading(NOW+6,status="idle",task="job-2",bed="30",target="0"),NOW+6)
		self.assertEqual(self.kinds(),["complete","cooling"])
		self.monitor.update(reading(NOW+7,status="preheating",task="job-3",bed="30",target="0"),NOW+7)
		self.assertEqual(self.kinds(),["complete"])

	def test_short_outage_followed_by_idle_does_not_infer_completion(self):
		self.monitor.update(reading(NOW,progress="100",layer="30"),NOW)
		self.monitor.update(None,NOW+5)
		self.monitor.update(reading(NOW+180,status="idle",bed="29",target="0"),NOW+180)
		self.monitor.update(reading(NOW+185,status="idle",bed="29",target="0"),NOW+185)
		self.assertEqual(self.kinds(),[])

	def test_final_layers_then_idle_with_cleared_task_fields_allows_pickup(self):
		self.monitor.update(reading(NOW),NOW)
		self.monitor.update(reading(NOW+40,progress="99",layer="30"),NOW+40)
		idle=reading(NOW+43,status="idle",task="",file_name="",progress="unknown",layer="0",total="unknown",
		             target="0",bed="45",reason="unknown")
		self.monitor.update(idle,NOW+43)
		self.assertEqual(self.kinds(),[])
		self.monitor.update(idle,NOW+47)
		self.assertEqual(self.kinds(),["complete"])
		self.assertEqual(self.targets("complete"),{HA_NOTIFICATION})
		self.monitor.update(reading(NOW+90,status="idle",bed="30",target="0",task="",file_name=""),NOW+90)
		self.assertEqual(self.targets("cooling"),{HA_NOTIFICATION,"notify.mobile_app_test"})

	def test_complete_is_preserved_when_job_fields_are_cleared_first(self):
		self.monitor.update(reading(NOW),NOW)
		self.monitor.update(reading(NOW+5,status="complete",task="",file_name="",target="0"),NOW+5)
		self.assertEqual(self.kinds(),["complete"])

	def test_idle_after_preheat_or_mid_print_does_not_signal_success(self):
		for offset,status in ((0,"preheating"),(1,"idle"),(6,"idle"),(7,"printing"),(8,"idle"),(13,"idle")):
			self.monitor.update(reading(NOW+offset,status=status,target="0"),NOW+offset)
		self.assertEqual(self.kinds(),[])

	def test_late_cancel_near_last_layer_removes_candidate(self):
		for offset,status in ((0,"printing"),(1,"idle"),(2,"stopped"),(8,"idle")):
			self.monitor.update(reading(NOW+offset,status=status,progress="100",layer="30",target="0"),NOW+offset)
		self.assertEqual(self.kinds(),[])

	def test_idle_from_another_task_does_not_confirm_success(self):
		self.monitor.update(reading(NOW,progress="100",layer="30"),NOW)
		for offset in (2,7):
			self.monitor.update(reading(NOW+offset,status="idle",task="job-2",target="0"),NOW+offset)
		self.assertEqual(self.kinds(),[])

	def test_native_bell_only_for_nonblocking_warnings(self):
		for offset in (0,3):
			self.monitor.update(reading(NOW+offset,reason="filament_about_to_runout"),NOW+offset)
		self.assertEqual(self.targets("error"),{HA_NOTIFICATION})

	def test_native_bell_and_mobile_for_filament_failure_during_print(self):
		for offset in (0,3):
			self.monitor.update(reading(NOW+offset,status="paused",reason="filament_runout"),NOW+offset)
		self.assertEqual(self.targets("error"),{HA_NOTIFICATION,"notify.mobile_app_test"})

	def test_brief_failed_transition_is_delivered_as_print_failure(self):
		start=reading(NOW)
		self.monitor.update(start,NOW)
		client=runtime.HomeAssistant(CONFIG,self.monitor,"test-token")
		entity=FIELDS["print_status"]
		for offset,status in ((1,"failed"),(2,"idle")):
			client._apply(start.states,{
				"entity_id":entity,
				"old_state":start.states[entity],
				"new_state":reading(NOW+offset,status=status).states[entity],
			},NOW+offset)
		self.assertEqual(self.targets("error"),{HA_NOTIFICATION,"notify.mobile_app_test"})

	def test_progress_entities_default_to_printer_prefix(self):
		options={field:entity for field,entity in FIELDS.items() if field not in ("percent_complete","current_layer","total_layers")}
		config=Config.from_options(options)
		self.assertEqual(config.entities["percent_complete"],"sensor.cc2_percent_complete")
		self.assertEqual(config.entities["current_layer"],"sensor.cc2_current_layer")
		self.assertEqual(config.entities["total_layers"],"sensor.cc2_total_layers")
		self.assertEqual(config.targets,())

	def test_error_details_repeat_only_after_a_real_clear(self):
		self.monitor.update(reading(NOW,status="paused",reason="error"),NOW)
		self.monitor.update(reading(NOW+1,status="paused",reason="filament_runout"),NOW+1)
		self.monitor.update(reading(NOW+4,status="paused",reason="filament_runout"),NOW+4)
		self.monitor.update(reading(NOW+5,status="paused",reason="unavailable"),NOW+5)
		self.monitor.update(reading(NOW+9,status="paused",reason="filament_runout"),NOW+9)
		self.assertEqual(self.kinds(),["error"])
		self.monitor.update(reading(NOW+10,status="paused"),NOW+10)
		self.monitor.update(reading(NOW+13,status="paused"),NOW+13)
		self.monitor.update(reading(NOW+14,status="paused",reason="filament_runout"),NOW+14)
		self.monitor.update(reading(NOW+17,status="paused",reason="filament_runout"),NOW+17)
		self.assertEqual(self.kinds(),["error","error"])

	def test_generic_error_is_upgraded_using_the_same_companion_tag(self):
		for offset in (0,3):
			self.monitor.update(reading(NOW+offset,status="error"),NOW+offset)
		first=self.monitor.due(NOW+3)[0]
		self.monitor.delivery(first,NOW+3,sent=True)
		for offset in (4,7):
			self.monitor.update(reading(NOW+offset,status="error",reason="filament_jam"),NOW+offset)
		detailed=self.monitor.due(NOW+7)[0]
		self.assertEqual(first["tag"],detailed["tag"])
		self.assertIn("filament_jam",detailed["message"])

	def test_error_code_keeps_its_original_spelling(self):
		for offset in (0,3):
			self.monitor.update(reading(NOW+offset,status="paused",reason="ERR-X23"),NOW+offset)
		self.assertIn("ERR-X23",self.monitor.due(NOW+3)[0]["message"])

	def test_completion_and_cooling_queue_is_durable_and_ordered(self):
		self.monitor.update(reading(NOW),NOW)
		self.monitor.update(reading(NOW+1,status="complete",bed="28",target="0"),NOW+1)
		first=self.monitor.due(NOW+1)
		self.assertEqual([(row["kind"],row["target"]) for row in first],[
			("complete",HA_NOTIFICATION),("cooling","notify.mobile_app_test"),
		])
		self.monitor.delivery(first[0],NOW+1,sent=False)
		self.monitor.delivery(first[1],NOW+1,sent=True)
		self.assertEqual(self.monitor.due(NOW+2),[])
		self.monitor.close()
		self.open_monitor()
		self.monitor.update(reading(NOW+6,status="idle",bed="28",target="0"),NOW+6)
		retry=self.monitor.due(NOW+6)[0]
		self.assertEqual(retry["tag"],first[0]["tag"])
		self.monitor.delivery(retry,NOW+6,sent=True)
		self.assertEqual([row["kind"] for row in self.monitor.due(NOW+6)],["cooling"])

	def test_previous_version_queue_migrates_to_bell_once(self):
		with self.monitor.db:
			self.monitor.db.execute("PRAGMA user_version=0")
			self.monitor.db.executemany("""
				INSERT INTO outbox (printer,target,kind,tag,title,message,due) VALUES (?,?,?,?,?,?,?)
			""",[(self.monitor.printer,"notify.mobile_app_test",kind,f"cc2-{kind}-old","title","message",NOW)
			     for kind in ("complete","offline","recovery","error","cooling")])
		self.monitor.close()
		self.open_monitor()
		for kind in ("complete","error"):
			self.assertEqual(self.targets(kind),{HA_NOTIFICATION})
		for kind in ("offline","recovery"):
			self.assertEqual(self.targets(kind),set())
		self.assertEqual(self.targets("cooling"),{HA_NOTIFICATION,"notify.mobile_app_test"})
		ha_end=next(row for row in self.monitor.due(NOW) if row["kind"] == "complete")
		self.monitor.delivery(ha_end,NOW,sent=True)
		self.monitor.close()
		self.open_monitor()
		self.assertEqual(self.targets("complete"),set())

	def test_outage_without_recorded_printing_in_previous_version_does_not_report_recovery(self):
		self.monitor.state["gap"]={"since":NOW,"key":"old-gap","reason":"offline","alerted":True}
		with self.monitor.db:
			self.monitor._save("")
			self.monitor.db.execute("PRAGMA user_version=1")
		self.monitor.close()
		self.open_monitor()
		self.monitor.update(reading(NOW+400,status="idle",target="0"),NOW+400)
		self.assertEqual(self.kinds(),[])

	def test_write_failure_rolls_back_both_outbox_and_checkpoint(self):
		self.monitor.update(reading(NOW),NOW)
		self.monitor.db.execute("""
			CREATE TRIGGER reject_state BEFORE INSERT ON printer_state
			BEGIN SELECT RAISE(ABORT,'write failure'); END
		""")
		with self.assertRaises(sqlite3.IntegrityError):
			self.monitor.update(reading(NOW+1,status="complete",bed="28",target="0"),NOW+1)
		self.assertEqual(self.kinds(),[])
		self.monitor.db.execute("DROP TRIGGER reject_state")
		self.monitor.update(reading(NOW+1,status="complete",bed="28",target="0"),NOW+1)
		self.assertEqual(self.kinds(),["complete","cooling"])


class Cc2FanTests(unittest.TestCase):
	def setUp(self):
		self.temp=TemporaryDirectory()
		self.addCleanup(self.temp.cleanup)
		self.path=Path(self.temp.name)/"test.sqlite3"
		self.open_monitor()

	def open_monitor(self,config=FAN_CONFIG):
		self.monitor=Monitor(self.path,config)
		self.addCleanup(self.monitor.close)

	def commands(self):
		return {entity:command.percentage for entity,command in self.monitor.fan_commands.items()}

	def test_default_speed_and_override_are_applied_independently(self):
		self.monitor.close()
		config=fan_config(cooling_fan_speed_percent=60,cooling_fan_overrides=[{"entity_id":FANS[1],"percentage":40}])
		self.open_monitor(config)
		for offset,status in enumerate(("printing","complete","idle")):
			self.monitor.update(
				fan_reading(NOW+offset,status=status,bed="45",target="0",speeds=(100,100),config=config),NOW+offset,
			)
		self.assertEqual(self.commands(),{FANS[0]:60,FANS[1]:40})
		self.monitor.update(
			fan_reading(NOW+3,status="idle",bed="43",target="0",speeds=(60,40),config=config),NOW+3,
		)
		self.assertEqual(self.commands(),{})

	def test_zero_override_skips_fan_and_turns_it_off_if_previously_controlled(self):
		config=fan_config(cooling_fan_overrides=[{"entity_id":FANS[1],"percentage":0}])
		for offset,status in enumerate(("printing","complete","idle")):
			self.monitor.update(fan_reading(NOW+offset,status=status,bed="45",target="0"),NOW+offset)
		self.monitor.close()
		self.open_monitor(config)
		self.monitor.update(
			fan_reading(NOW+3,status="idle",bed="45",target="0",speeds=(100,100),config=config),NOW+3,
		)
		self.assertEqual(self.commands(),{FANS[1]:0})
		self.monitor.fan_stop_sent(self.monitor.fan_commands[FANS[1]])
		self.monitor.update(
			fan_reading(NOW+4,status="idle",bed="44",target="0",speeds=(100,0),config=config),NOW+4,
		)
		self.assertEqual(self.commands(),{})
		self.assertEqual(self.monitor.fan_entities,{FANS[0]})

	def test_invalid_and_duplicate_speed_options_are_rejected(self):
		for speed in (-1,101,43.5,True):
			with self.subTest(speed=speed), self.assertRaises(ValueError):
				fan_config(cooling_fan_speed_percent=speed)
		with self.assertRaises(ValueError):
			fan_config(cooling_fan_overrides=[{"entity_id":FANS[0],"percentage":101}])
		with self.assertRaises(ValueError):
			fan_config(cooling_fan_overrides=[
				{"entity_id":FANS[0],"percentage":60},{"entity_id":FANS[0],"percentage":40},
			])

	def test_printing_to_idle_starts_both_fans_until_existing_pickup_threshold(self):
		self.monitor.update(fan_reading(NOW,progress="100",layer="30"),NOW)
		self.assertEqual(self.commands(),{})
		self.monitor.update(fan_reading(NOW+1,status="idle",bed="50",target="0"),NOW+1)
		self.assertEqual(self.commands(),{})
		self.monitor.update(fan_reading(NOW+5,status="idle",bed="50",target="0"),NOW+5)
		self.assertEqual(self.commands(),dict.fromkeys(FANS,100))
		self.monitor.update(fan_reading(NOW+6,status="idle",bed="31",target="0",speeds=(100,100)),NOW+6)
		self.assertEqual(self.commands(),{})
		self.monitor.update(fan_reading(NOW+7,status="idle",bed="30",target="0",speeds=(100,100),reason="camera_error"),NOW+7)
		self.assertEqual(self.commands(),dict.fromkeys(FANS,0))
		for command in list(self.monitor.fan_commands.values()):
			self.monitor.fan_stop_sent(command)
		self.monitor.update(fan_reading(NOW+7.5,status="idle",bed="30",target="0",speeds=(100,100)),NOW+7.5)
		self.assertEqual(self.commands(),dict.fromkeys(FANS,0))
		self.monitor.update(fan_reading(NOW+8,status="idle",bed="31",target="0"),NOW+8)
		self.assertEqual(self.commands(),{})

	def test_owned_fans_survive_restart_and_wait_for_fresh_bed_after_gap(self):
		for offset,status in enumerate(("printing","complete","idle")):
			self.monitor.update(fan_reading(NOW+offset,status=status,bed="45",target="0",speeds=(100,0)),NOW+offset)
		self.assertEqual(self.commands(),{FANS[1]:100})
		self.monitor.update(None,NOW+10)
		self.assertEqual(self.commands(),{})
		self.monitor.close()
		self.open_monitor()
		cached=fan_reading(NOW+190,status="idle",bed="29",target="0",speeds=(100,100))
		cached.states[FIELDS["bed_temperature"]]=fan_reading(NOW+9,bed="29").state("bed_temperature")
		self.monitor.update(cached,NOW+190)
		self.assertEqual(self.commands(),{})
		self.monitor.update(fan_reading(NOW+191,status="idle",bed="28",target="0",speeds=(100,100)),NOW+191)
		self.assertEqual(self.commands(),dict.fromkeys(FANS,0))

	def test_new_job_discards_pending_fan_commands(self):
		for offset,status in enumerate(("printing","complete","idle")):
			self.monitor.update(fan_reading(NOW+offset,status=status,bed="45",target="0"),NOW+offset)
		self.assertEqual(self.commands(),dict.fromkeys(FANS,100))
		self.monitor.update(fan_reading(NOW+3,status="preheating",task="job-2"),NOW+3)
		self.assertEqual(self.commands(),{})
		self.assertNotIn("cooling",self.monitor.state)

	def test_no_fan_commands_for_unknown_job_active_heater_or_invalid_temperature(self):
		self.monitor.update(fan_reading(NOW,status="idle",bed="45",target="0"),NOW)
		self.assertEqual(self.commands(),{})
		self.monitor.update(fan_reading(NOW+1),NOW+1)
		self.monitor.update(fan_reading(NOW+2,status="complete",bed="45",target="60"),NOW+2)
		self.monitor.update(fan_reading(NOW+3,status="idle",bed="45",target="60"),NOW+3)
		self.assertEqual(self.commands(),{})
		self.monitor.update(fan_reading(NOW+4,status="idle",bed="unknown",target="0"),NOW+4)
		self.assertEqual(self.commands(),{})
		self.monitor.update(fan_reading(NOW+5,status="idle",bed="45",target="0",speeds=(None,0)),NOW+5)
		self.assertEqual(self.commands(),{FANS[1]:100})

	def test_cooling_is_opt_in_and_disabling_it_stops_previously_started_fans(self):
		for offset,status in enumerate(("printing","complete","idle")):
			self.monitor.update(fan_reading(NOW+offset,status=status,bed="45",target="0"),NOW+offset)
		self.assertEqual(self.commands(),dict.fromkeys(FANS,100))
		self.monitor.close()
		self.open_monitor(CONFIG)
		self.assertEqual(self.monitor.fan_entities,set(FANS))
		self.monitor.update(fan_reading(NOW+3,status="idle",bed="45",target="0",config=CONFIG,speeds=(100,100)),NOW+3)
		self.assertEqual(self.commands(),dict.fromkeys(FANS,0))
		for command in list(self.monitor.fan_commands.values()):
			self.monitor.fan_stop_sent(command)
		self.monitor.update(fan_reading(NOW+4,status="idle",bed="44",target="0",config=CONFIG),NOW+4)
		self.assertEqual(self.commands(),{})


class Cc2TransportTests(unittest.IsolatedAsyncioTestCase):
	async def test_fan_speed_and_stop_use_native_ha_actions_and_retry(self):
		config=fan_config(cooling_fan_speed_percent=60,cooling_fan_overrides=[{"entity_id":FANS[1],"percentage":40}])
		with TemporaryDirectory() as directory, closing(Monitor(Path(directory)/"test.sqlite3",config)) as monitor:
			started=asyncio.Event()
			stopped=asyncio.Event()
			calls=[]

			async def fan(request):
				calls.append((request.match_info["action"],await request.json(),request.headers.get("Authorization")))
				if len(calls) == 1:
					return web.Response(status=503)
				if len(calls) == 3:
					started.set()
				if len(calls) == 5:
					stopped.set()
				return web.json_response([])

			app=web.Application()
			app.router.add_post("/core/api/services/fan/{action}",fan)
			async with TestServer(app) as server, ClientSession() as session:
				host,port=server.host,server.port
				client=runtime.HomeAssistant(config,monitor,"test-token")
				now=time.time()
				for offset,status in enumerate(("printing","complete","idle")):
					monitor.update(fan_reading(now+offset,status=status,bed="45",target="0",config=config),now+offset)
				with patch.multiple(runtime,CORE_REST=f"http://{host}:{port}/core/api",FAN_RETRY_SECONDS=0.1):
					task=asyncio.create_task(client.control_fans(session))
					try:
						await asyncio.wait_for(started.wait(),3)
						monitor.update(
							fan_reading(now+3,status="idle",bed="30",target="0",speeds=(60,40),config=config),now+3,
						)
						await asyncio.wait_for(stopped.wait(),3)
					finally:
						task.cancel()
						await asyncio.gather(task,return_exceptions=True)
			self.assertEqual(calls,[
				("set_percentage",{"entity_id":entity,"percentage":speed},"Bearer test-token")
				for entity,speed in ((FANS[0],60),(FANS[1],40),(FANS[0],60))
			]+[("turn_off",{"entity_id":entity},"Bearer test-token") for entity in FANS])

	async def test_websocket_loss_resync_and_retry_through_supervisor_endpoints(self):
		with TemporaryDirectory() as directory, closing(Monitor(Path(directory)/"test.sqlite3",CONFIG)) as monitor:
			first_ping=asyncio.Event()
			delivered=asyncio.Event()
			connections=0
			received=[]
			failure=[]

			async def core(request):
				nonlocal connections
				socket=web.WebSocketResponse()
				await socket.prepare(request)
				connections+=1
				first=connections == 1
				await socket.send_json({"type":"auth_required"})
				auth=await socket.receive_json()
				if auth != {"type":"auth","access_token":"test-token"}:
					failure.append(auth)
				await socket.send_json({"type":"auth_ok"})
				async for frame in socket:
					msg=frame.json()
					reply={"id":msg["id"],"type":"result","success":True}
					if msg["type"] == "get_states":
						snapshot=reading(time.time(),status="idle" if first else "complete",bed="28",target="0")
						reply["result"]=list(snapshot.states.values())
					elif msg["type"] == "ping":
						if first:
							first_ping.set()
							continue
						reply={"id":msg["id"],"type":"pong"}
					await socket.send_json(reply)
					if first and msg["type"] == "get_states":
						entity=FIELDS["print_status"]
						update=reading(time.time()+0.001,status="printing").states[entity]
						await socket.send_json({"id":1,"type":"event","event":{
							"event_type":"state_changed","data":{
								"entity_id":entity,"old_state":snapshot.states[entity],"new_state":update,
							},
						}})
				return socket

			async def notify(request):
				if request.headers.get("Authorization") != "Bearer test-token":
					failure.append("missing REST token")
				payload=await request.json()
				received.append((request.path,payload))
				if len(received) == 1:
					return web.Response(status=503)
				if len(received) == 4:
					delivered.set()
				return web.json_response([])

			app=web.Application()
			app.router.add_get("/core/websocket",core)
			app.router.add_post("/core/api/services/notify/mobile_app_test",notify)
			app.router.add_post("/core/api/services/persistent_notification/create",notify)
			async with TestServer(app) as server:
				host,port=server.host,server.port
				with patch.multiple(runtime,CORE_WS=f"ws://{host}:{port}/core/websocket",
				                    CORE_REST=f"http://{host}:{port}/core/api",
				                    SCAN_INTERVAL=0.025,PING_INTERVAL=0.2,TIMEOUT=0.12):
					task=asyncio.create_task(runtime.run(CONFIG,monitor,"test-token"))
					try:
						await asyncio.wait_for(first_ping.wait(),3)
						await asyncio.wait_for(delivered.wait(),10)
					finally:
						task.cancel()
						await asyncio.gather(task,return_exceptions=True)
			self.assertFalse(failure)
			self.assertGreaterEqual(connections,2)
			bell=[payload for path,payload in received if path.endswith("/persistent_notification/create")]
			mobile=[payload for path,payload in received if path.endswith("/notify/mobile_app_test")]
			self.assertEqual(len(bell),3)
			self.assertEqual(len(mobile),1)
			self.assertEqual(bell[0]["notification_id"],bell[1]["notification_id"])
			self.assertIn("druk zakończony",bell[1]["title"])
			self.assertIn("gotowy do odebrania",bell[2]["title"])
			self.assertIn("gotowy do odebrania",mobile[0]["title"])

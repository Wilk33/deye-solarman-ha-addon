from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from .model import ACTIVE,CANCELED,ERROR_TEXT,GENERIC,QUIET,WARNINGS,Config,Reading


LOG=logging.getLogger(__name__)
TITLE="Drukarka 3D CC2"
HA_NOTIFICATION="persistent_notification.create"
ERROR_SETTLE_SECONDS=3
IDLE_SETTLE_SECONDS=4


@dataclass(frozen=True)
class FanCommand:
	job_key: str
	entity_id: str
	percentage: int


def same_job(job: dict[str,Any],reading: Reading) -> bool:
	task_id=reading.text("task_id")
	file_name=reading.text("file_name")
	if task_id and job["task_id"]:
		if task_id == job["task_id"]:
			return not (file_name and job["file_name"] and file_name != job["file_name"])
		# Elegoo Printer 2.17.0 can synthesize cc2_<hash> from the file name.
		# Python salts that hash on each Home Assistant Core startup.
		if not any(item.startswith("cc2_") for item in (task_id,job["task_id"])):
			return False
	return bool(file_name and file_name == job["file_name"])


def matching_terminal(job: dict[str,Any],reading: Reading) -> bool:
	task_id=reading.text("task_id")
	file_name=reading.text("file_name")
	if task_id and job["task_id"] and task_id != job["task_id"]:
		return same_job(job,reading)
	return not (file_name and job["file_name"] and file_name != job["file_name"])


class Monitor:
	def __init__(self,path: Path,config: Config) -> None:
		self.config=config
		self.printer=config.entities["print_status"]
		self.cooling_speeds: dict[str,int]={}
		if config.post_print_cooling:
			for fan in config.cooling_fans:
				speed=config.cooling_fan_overrides.get(fan,config.cooling_fan_speed_percent)
				if speed:
					self.cooling_speeds[fan]=speed
		self.db=sqlite3.connect(path)
		self.db.row_factory=sqlite3.Row
		self.db.executescript("""
			CREATE TABLE IF NOT EXISTS printer_state (
				printer TEXT PRIMARY KEY, payload TEXT NOT NULL
			);
			CREATE TABLE IF NOT EXISTS outbox (
				id INTEGER PRIMARY KEY AUTOINCREMENT,
				printer TEXT NOT NULL, target TEXT NOT NULL, kind TEXT NOT NULL,
				tag TEXT NOT NULL, title TEXT NOT NULL, message TEXT NOT NULL,
				attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL,
				UNIQUE (printer,target,tag)
			);
		""")
		row=self.db.execute("SELECT payload FROM printer_state WHERE printer=?",(self.printer,)).fetchone()
		self.state=json.loads(row["payload"]) if row else {}
		self.last_print_status=""
		self.cooling_safe=False
		self.fan_commands: dict[str,FanCommand]={}
		self.fan_off_accepted: set[FanCommand]=set()
		self.error_candidate: tuple[str,float,bool] | None=None
		with self.db:
			db_version=self.db.execute("PRAGMA user_version").fetchone()[0]
			if db_version == 0:
				self.db.execute("""
					INSERT OR IGNORE INTO outbox (printer,target,kind,tag,title,message,due)
					SELECT printer,?,kind,tag,title,message,MIN(due)
					FROM outbox GROUP BY printer,kind,tag,title,message
				""",(HA_NOTIFICATION,))
				self.db.execute(
					"DELETE FROM outbox WHERE target != ? AND kind != 'cooling'",
					(HA_NOTIFICATION,),
				)
			if db_version < 2:
				# Older alerts cannot be attributed to an exact printing status.
				self.db.execute("DELETE FROM outbox WHERE kind IN ('offline','recovery')")
				self.db.execute("PRAGMA user_version=2")
			targets=(HA_NOTIFICATION,*config.targets)
			placeholders=",".join("?" for _ in targets)
			self.db.execute(
				f"DELETE FROM outbox WHERE printer=? AND target NOT IN ({placeholders})",
				(self.printer,*targets),
			)

	def close(self) -> None:
		self.db.close()

	@property
	def fan_entities(self) -> set[str]:
		return set(self.cooling_speeds).union((self.state.get("cooling") or {}).get("active_fans",()))

	def invalidate_controls(self) -> None:
		self.cooling_safe=False
		self.fan_commands.clear()

	def observe_print_status(self,status: str) -> None:
		if status:
			self.last_print_status=status

	def _save(self,before: str) -> None:
		payload=json.dumps(self.state,ensure_ascii=False)
		if payload != before:
			self.db.execute(
				"INSERT OR REPLACE INTO printer_state (printer,payload) VALUES (?,?)",
				(self.printer,payload),
			)

	def _enqueue(self,kind: str,key: str,title: str,message: str,now: float,*,mobile: bool=False) -> None:
		targets=(HA_NOTIFICATION,*self.config.targets) if mobile else (HA_NOTIFICATION,)
		tag=f"cc2-{kind}-{key}"
		self.db.executemany("""
			INSERT OR IGNORE INTO outbox (printer,target,kind,tag,title,message,due)
			VALUES (?,?,?,?,?,?,?)
		""",((self.printer,target,kind,tag,f"{TITLE} - {title}",message,now) for target in targets))
		LOG.info("Dodano powiadomienie do kolejki: %s",kind)

	def _cancel_cooling(self) -> None:
		cooling=self.state.pop("cooling",None)
		self.state.pop("temperature_invalid",None)
		self.db.execute("DELETE FROM outbox WHERE printer=? AND kind='cooling'",(self.printer,))
		self.invalidate_controls()
		self.fan_off_accepted.clear()
		if cooling and cooling.get("active_fans"):
			LOG.info("Zakończono sterowanie wentylatorami CC2 po zmianie zadania lub statusu")

	def _has_pending_cooling(self) -> bool:
		cooling=self.state.get("cooling")
		if not cooling:
			return False
		if not cooling.get("queued") or cooling.get("active_fans"):
			return True
		return self.db.execute(
			"SELECT 1 FROM outbox WHERE printer=? AND kind='cooling' LIMIT 1",(self.printer,),
		).fetchone() is not None

	def _gap(self,now: float,reason: str,monitoring: bool) -> None:
		if not self.state.get("gap"):
			during_printing=self.last_print_status == "printing"
			self.state["gap"]={"since":now,"key":uuid4().hex,"reason":reason,"during_printing":during_printing}
			LOG.log(logging.WARNING if during_printing else logging.INFO,"Wstrzymano ocenę stanu CC2: %s",reason)
		gap=self.state["gap"]
		if monitoring:
			self.state["bed_after"]=max(self.state.get("bed_after",0),gap["since"])
			if job:=self.state.get("job"):
				job.pop("end_evidence",None)
				job["evidence_after"]=max(job.get("evidence_after",0),gap["since"])
		seconds=self.config.offline_after
		if gap.get("during_printing") and seconds and not gap.get("alerted") and now-gap["since"] >= seconds:
			self._enqueue("offline",gap["key"],"ALARM - utrata telemetrii w trakcie druku",
				f"Ostatni status druku to printing. Od co najmniej {seconds} s nie można potwierdzić stanu drukarki. "
				f"{gap['reason']}.",now)
			gap["alerted"]=True
		self.cooling_safe=False
		self.error_candidate=None

	def _finish(self,job: dict[str,Any],reading: Reading,now: float,*,inferred: bool=False) -> None:
		self.state.pop("job",None)
		self.state["cooling"]=job
		job["file_name"]=reading.text("file_name") or job["file_name"]
		name=job["file_name"] or "nieznany"
		description="Koniec druku rozpoznano po ostatnich warstwach i przejściu do bezczynności."
		if not inferred:
			description="Druk zakończony pomyślnie."
		self._enqueue("complete",job["key"],"druk zakończony",
			f"Plik: {name}. {description} Oczekiwanie na ostygnięcie stołu.",now)
		LOG.info("Rozpoznano koniec wydruku CC2: %s", "ostatnie warstwy i idle" if inferred else "complete")

	def _track_job(self,reading: Reading) -> None:
		job=self.state.get("job")
		task_id=reading.text("task_id")
		file_name=reading.text("file_name")
		if job and not job.get("idle_since") and (not (task_id or file_name) or same_job(job,reading)):
			job["task_id"]=task_id or job["task_id"]
			job["file_name"]=file_name or job["file_name"]
		elif task_id or file_name:
			job={"key":uuid4().hex,"task_id":task_id,"file_name":file_name}
			self.state["job"]=job
		else:
			self.state.pop("job",None)
			return
		if reading.status in {"paused","pausing"} or (reading.error and reading.error.lower() not in WARNINGS):
			job.pop("end_evidence",None)
			job["evidence_after"]=max(job.get("evidence_after",0),reading.changed_at("print_status"))
		elif reading.status == "printing":
			start=job.setdefault("printing_since",reading.changed_at("print_status"))
			if end:=reading.final_layers_at(max(start,job.get("evidence_after",0))):
				job["end_evidence"]=end

	def _check_idle(self,job: dict[str,Any],reading: Reading,now: float) -> None:
		idle=job.setdefault("idle_since",max(reading.changed_at("print_status"),now))
		if now-idle < IDLE_SETTLE_SECONDS:
			return
		end=job.get("end_evidence",0)
		active_error=reading.error and reading.error.lower() not in WARNINGS
		if (not end or not 0 <= idle-end <= self.config.stale_after
				or not matching_terminal(job,reading) or active_error):
			self.state.pop("job")
			LOG.info("Drukarka wróciła do idle bez potwierdzenia zakończenia śledzonego druku")
		elif reading.heat[1] == 0:
			self._finish(job,reading,now,inferred=True)
		elif now-idle > self.config.stale_after:
			self.state.pop("job")
			LOG.info("Brak potwierdzenia wyłączenia grzałki stołu po przejściu do idle")

	def _job(self,reading: Reading,now: float) -> None:
		status=reading.status
		job=self.state.get("job")
		if status in ACTIVE:
			self.state["working"]=True
			if self.state.get("cooling"):
				self._cancel_cooling()
			self._track_job(reading)
			return
		if status in (QUIET | CANCELED):
			self.state.pop("working",None)
		if status in CANCELED:
			self.state.pop("job",None)
			if self.state.get("cooling"):
				self._cancel_cooling()
		elif status == "error" and job:
			job.pop("end_evidence",None)
			job["evidence_after"]=reading.changed_at("print_status")
		elif status == "complete" and job and matching_terminal(job,reading):
			if (reading.text("task_id") or reading.text("file_name")
					or reading.changed_at("print_status") > max(job.get("printing_since",0),job.get("evidence_after",0))):
				self._finish(job,reading,now)
		elif status == "idle" and job:
			self._check_idle(job,reading,now)

	def _errors(self,reading: Reading,now: float,*,confirmed: bool=False) -> None:
		code=reading.error
		if code is None:
			self.error_candidate=None
			return
		episode=self.state.get("error")
		if episode and code == episode["code"]:
			self.error_candidate=None
			return
		if episode and episode["code"].lower() not in GENERIC and code.lower() in GENERIC:
			# The detail entity can clear while the generic state is still asserted.
			self.error_candidate=None
			return
		if not self.error_candidate or self.error_candidate[0] != code:
			mobile=bool(self.state.get("working") or self.state.get("job") or reading.status in {"error","failed"})
			self.error_candidate=(code,now,mobile)
		if not confirmed and now-self.error_candidate[1] < ERROR_SETTLE_SECONDS:
			return
		upgrading=bool(episode and episode["code"].lower() in GENERIC and code.lower() not in GENERIC)
		mobile=(self.error_candidate[2] or bool(upgrading and episode.get("mobile"))) and code.lower() not in WARNINGS
		self.error_candidate=None
		if not code:
			self.state.pop("error",None)
			return
		key=episode["key"] if upgrading else uuid4().hex
		self.state["error"]={"key":key,"code":code,"mobile":mobile}
		description=ERROR_TEXT.get(code.lower(),"Błąd drukarki")
		# Keep the Companion tag when a generic error gains a detailed reason.
		self.db.execute("DELETE FROM outbox WHERE printer=? AND tag=?",(self.printer,f"cc2-error-{key}"))
		title="ALARM - awaria druku" if mobile else "ALARM - błąd drukarki"
		if code.lower() in WARNINGS:
			title="ostrzeżenie"
		self._enqueue("error",key,title,f"{description} ({code}). Sprawdź drukarkę.",now,mobile=mobile)

	def update(self,reading: Reading | None,now: float,*,job_only: bool=False) -> None:
		before=json.dumps(self.state,ensure_ascii=False)
		candidate=self.error_candidate
		fan_off_accepted=self.fan_off_accepted.copy()
		try:
			with self.db:
				self._update(reading,now,job_only)
				self._save(before)
		except sqlite3.Error:
			self.state=json.loads(before)
			self.error_candidate=candidate
			self.fan_off_accepted=fan_off_accepted
			self.invalidate_controls()
			raise

	def _update(self,reading: Reading | None,now: float,job_only: bool) -> None:
		self.invalidate_controls()
		monitoring=bool(self.state.get("working") or self.state.get("job") or self._has_pending_cooling())
		if reading is None:
			self._gap(now,"Brak połączenia z Home Assistant",monitoring)
			return
		bed,target=reading.heat
		self.observe_print_status(reading.status)
		monitoring=monitoring or reading.status in ACTIVE
		if not reading.status:
			self._gap(now,"Encja statusu druku jest niedostępna",monitoring)
			return
		if monitoring and now-reading.changed > self.config.stale_after:
			self._gap(now,"Wartości telemetrii drukarki przestały się zmieniać",monitoring)
			return
		gap=self.state.get("gap")
		if gap:
			if monitoring and reading.changed < gap["since"]:
				self._gap(now,gap["reason"],monitoring)
				return
			self.state.pop("gap")
			LOG.info("Odebrano bieżącą telemetrię CC2")
			if gap.get("during_printing") and gap.get("alerted"):
				self._enqueue("recovery",gap["key"],"telemetria wróciła",
					"Home Assistant znów odbiera dane drukarki.",now)
		self._job(reading,now)
		if reading.status == "failed" or job_only and reading.status == "error":
			self._errors(reading,now,confirmed=True)
		if job_only:
			return
		self._errors(reading,now)
		cooling=self.state.get("cooling")
		if not cooling:
			if not self.state.get("job"):
				self.state.pop("bed_after",None)
			return
		if bed is None or target is None:
			if not self.state.get("temperature_invalid"):
				self.state["temperature_invalid"]=True
				self.state["bed_after"]=max(self.state.get("bed_after",0),now)
				LOG.warning("Wstrzymano powiadomienie o odbiorze. Brak prawidłowej temperatury stołu.")
			return
		self.state.pop("temperature_invalid",None)
		if reading.text("task_id") and cooling["task_id"] and not same_job(cooling,reading):
			self._cancel_cooling()
			return
		self.cooling_safe=(
			reading.status in QUIET and target == 0 and bed <= self.config.threshold
			and reading.bed_changed >= self.state.get("bed_after",0)
			and (cooling.get("queued") or now-reading.bed_changed <= self.config.stale_after)
			and now-reading.changed <= self.config.stale_after
		)
		if self.cooling_safe and not cooling.get("queued"):
			cooling["queued"]=True
			self._enqueue("cooling",cooling["key"],"wydruk gotowy do odebrania",
				f"Plik: {cooling['file_name'] or 'nieznany'}. Stół ostygł do {bed:g}°C.",now,mobile=True)
		if (reading.status == "idle" and target == 0
				and reading.bed_changed >= self.state.get("bed_after",0)
				and now-reading.bed_changed <= self.config.stale_after):
			self._plan_fans(reading,cooling,bed)

	def _plan_fans(self,reading: Reading,cooling: dict[str,Any],bed: float) -> None:
		requested_fans={}
		if not cooling.get("queued") and bed > self.config.threshold:
			requested_fans=self.cooling_speeds
		active_fans=set(cooling.get("active_fans",()))
		for entity_id,requested_speed in requested_fans.items():
			speed=reading.fan_speed(entity_id)
			if speed is None:
				continue
			active_fans.add(entity_id)
			if speed != requested_speed:
				self.fan_commands[entity_id]=FanCommand(cooling["key"],entity_id,requested_speed)
		for entity_id in sorted(active_fans):
			if entity_id in requested_fans:
				continue
			speed=reading.fan_speed(entity_id)
			command=FanCommand(cooling["key"],entity_id,0)
			if speed == 0 and command in self.fan_off_accepted:
				active_fans.remove(entity_id)
				self.fan_off_accepted.discard(command)
			elif speed is not None:
				self.fan_commands[entity_id]=command
		if active_fans:
			cooling["active_fans"]=sorted(active_fans)
		else:
			cooling.pop("active_fans",None)

	def fan_stop_sent(self,command: FanCommand) -> None:
		cooling=self.state.get("cooling")
		if cooling and cooling["key"] == command.job_key and command.entity_id in cooling.get("active_fans",()):
			self.fan_off_accepted.add(command)

	def due(self,now: float) -> list[sqlite3.Row]:
		with closing(self.db.execute("""
			SELECT item.* FROM outbox AS item WHERE item.printer=? AND item.due<=? AND (
				item.kind!='cooling' OR (? AND NOT EXISTS (
					SELECT 1 FROM outbox AS prior WHERE prior.printer=item.printer AND prior.target=item.target
					AND prior.tag=replace(item.tag,'cc2-cooling-','cc2-complete-')
				))
			) ORDER BY item.id LIMIT 20
		""",(self.printer,now,self.cooling_safe))) as rows:
			return rows.fetchall()

	def delivery(self,row: sqlite3.Row,now: float,*,sent: bool) -> None:
		with self.db:
			if sent:
				self.db.execute("DELETE FROM outbox WHERE id=?",(row["id"],))
			else:
				delay=min(300,5*2**min(row["attempts"],6))
				self.db.execute("UPDATE outbox SET attempts=attempts+1,due=? WHERE id=?",(now+delay,row["id"]))

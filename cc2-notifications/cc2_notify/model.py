from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass,field
from datetime import datetime
from typing import Any


LOG=logging.getLogger(__name__)
ENTITY_FIELDS=(
	"print_status","task_id","file_name","bed_temperature","target_bed_temperature",
	"print_error_reason","print_error",
	"percent_complete","current_layer","total_layers",
)
PROGRESS_FIELDS=("percent_complete","current_layer","total_layers")
REQUIRED_FIELDS=("print_status","bed_temperature","target_bed_temperature")
ENTITY_ID=re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")
NOTIFY_ACTION=re.compile(r"^notify\.mobile_app_[a-z0-9_]+$")
MISSING={"","unknown","unavailable","none","null"}
ACTIVE={
	"printing","paused","pausing","resuming","preheating","leveling","homing",
	"file_checking","print_started","print_starting","printing_recovery","printers_checking",
	"resonance_testing","auto_leveling_completed","preheating_completed","homing_completed",
	"resonance_testing_completed",
}
CANCELED={"stopping","stopped","canceled","cancelled","failed"}
QUIET={"complete","idle"}
NO_ERROR={"0","ok","no_error","normal","success","none"}
MISSING_ERROR=MISSING-NO_ERROR
GENERIC={"error","unrecognized"}
WARNINGS={"filament_about_to_runout","camera_error","network_error","server_connect_failed","disconnect_app"}
ERROR_TEXT={
	"filament_runout":"Brak filamentu",
	"filament_about_to_runout":"Kończy się filament",
	"filament_jam":"Zablokowany filament",
	"temp_error":"Błąd temperatury",
	"level_failed":"Błąd poziomowania",
	"bed_adhesion_failed":"Problem z przyczepnością do stołu",
	"file_error":"Błąd pliku",
	"error":"Drukarka zgłosiła błąd",
	"unrecognized":"Integracja zgłosiła nierozpoznany kod błędu",
}


@dataclass(frozen=True)
class Config:
	entities: dict[str,str]
	telemetry: tuple[str,...]
	targets: tuple[str,...]
	threshold: float=30
	stale_after: int=120
	offline_after: int=300
	post_print_cooling: bool=False
	cooling_fans: tuple[str,...]=()
	cooling_fan_speed_percent: int=100
	cooling_fan_overrides: dict[str,int]=field(default_factory=dict)

	@classmethod
	def from_options(cls,options: dict[str,Any]) -> Config:
		entities={field: str(options.get(field) or "").strip() for field in ENTITY_FIELDS}
		missing=[field for field in REQUIRED_FIELDS if not entities[field]]
		if not any(entities[field] for field in ("task_id","file_name")):
			missing.append("task_id lub file_name")
		if missing:
			raise ValueError("Uzupełnij opcje "+", ".join(missing))
		for field in ("task_id","file_name","bed_temperature"):
			entity=entities[field]
			if entity.startswith("sensor.") and entity.endswith(f"_{field}"):
				prefix=entity.removesuffix(field)
				for name in PROGRESS_FIELDS:
					entities[name]=entities[name] or prefix+name
				break
		telemetry=tuple(dict.fromkeys(str(item).strip() for item in options.get("telemetry_entities",[])))
		targets=tuple(dict.fromkeys(str(item).strip() for item in options.get("notification_targets",[])))
		fans=tuple(dict.fromkeys(str(item).strip() for item in options.get("cooling_fans",[])))
		post_print_cooling=bool(options.get("post_print_cooling",False))
		default_speed=options.get("cooling_fan_speed_percent",100)
		if type(default_speed) is not int or not 0 <= default_speed <= 100:
			raise ValueError("cooling_fan_speed_percent musi być liczbą całkowitą od 0 do 100")
		overrides={}
		for item in options.get("cooling_fan_overrides") or []:
			if not isinstance(item,dict):
				raise ValueError("Wpis w cooling_fan_overrides musi zawierać entity_id i percentage")
			entity=str(item.get("entity_id","")).strip()
			speed=item.get("percentage")
			if not entity.startswith("fan.") or not ENTITY_ID.fullmatch(entity):
				raise ValueError("W cooling_fan_overrides użyj identyfikatorów encji fan.*")
			if entity in overrides:
				raise ValueError(f"W cooling_fan_overrides encja {entity} może wystąpić tylko raz")
			if type(speed) is not int or not 0 <= speed <= 100:
				raise ValueError(f"Prędkość {entity} musi być liczbą całkowitą od 0 do 100")
			overrides[entity]=speed
		if any(not ENTITY_ID.fullmatch(entity) for entity in (*filter(None,entities.values()),*telemetry)):
			raise ValueError("Opcje encji muszą zawierać identyfikatory w formacie domena.nazwa")
		mapped=[entity for entity in entities.values() if entity]
		if len(mapped) != len(set(mapped)):
			raise ValueError("Każde pole encji CC2 musi wskazywać inną encję")
		if any(not NOTIFY_ACTION.fullmatch(target) for target in targets):
			raise ValueError("W notification_targets użyj akcji notify.mobile_app_...")
		if any(not fan.startswith("fan.") or not ENTITY_ID.fullmatch(fan) for fan in fans):
			raise ValueError("W cooling_fans użyj identyfikatorów encji fan.*")
		if post_print_cooling and not fans:
			raise ValueError("Chłodzenie po wydruku wymaga co najmniej jednej encji w cooling_fans")
		if not (entities["print_error"] or entities["print_error_reason"]):
			LOG.warning("Brak encji błędów. Aplikacja będzie widziała tylko Print Status = error.")
		return cls(
			entities,telemetry,targets,float(options.get("cooling_threshold_c",30)),
			int(options.get("stale_after_seconds",120)),int(options.get("offline_alert_after_seconds",300)),
			post_print_cooling,fans,default_speed,overrides,
		)

	@property
	def watched(self) -> set[str]:
		return {value for value in self.entities.values() if value} | set(self.telemetry)


def value(state: dict[str,Any] | None) -> str:
	raw=str((state or {}).get("state") or "").strip()
	return "" if raw.lower() in MISSING else raw


def timestamp(raw: str | None) -> float:
	try:
		return datetime.fromisoformat(raw or "").timestamp()
	except (TypeError,ValueError,OverflowError):
		return 0


def temperature(state: dict[str,Any] | None) -> float | None:
	unit=(state or {}).get("attributes",{}).get("unit_of_measurement")
	if unit not in (None,"°C"):
		return None
	try:
		result=float(value(state))
	except ValueError:
		return None
	return result if math.isfinite(result) and -50 <= result <= 200 else None


@dataclass(frozen=True)
class Reading:
	states: dict[str,dict[str,Any]]
	config: Config

	def state(self,field: str) -> dict[str,Any] | None:
		return self.states.get(self.config.entities.get(field,""))

	def text(self,field: str) -> str:
		return value(self.state(field))

	def changed_at(self,field: str) -> float:
		return timestamp((self.state(field) or {}).get("last_changed"))

	def number(self,field: str) -> float:
		try:
			return float(self.text(field))
		except ValueError:
			return math.nan

	def final_layers_at(self,after: float) -> float:
		"""Track end-of-print evidence before the CC2 clears job sensors at idle."""
		progress=self.number("percent_complete")
		current=self.number("current_layer")
		total=self.number("total_layers")
		if not total.is_integer() or not current.is_integer() or not 1 <= current <= total:
			return 0
		if not (current == total and 99 <= progress <= 100 or current == total-1 and progress == 100):
			return 0
		observed=min(self.changed_at("percent_complete"),self.changed_at("current_layer"))
		if observed < after:
			return 0
		return max(self.changed_at("percent_complete"),self.changed_at("current_layer"))

	def fan_speed(self,entity_id: str) -> int | None:
		state=self.states.get(entity_id)
		if value(state) == "off":
			return 0
		if value(state) == "on":
			percentage=state.get("attributes",{}).get("percentage")
			if type(percentage) is int and 0 < percentage <= 100:
				return percentage
		return None

	@property
	def status(self) -> str:
		return self.text("print_status").lower()

	@property
	def heat(self) -> tuple[float | None,float | None]:
		return temperature(self.state("bed_temperature")),temperature(self.state("target_bed_temperature"))

	@property
	def bed_changed(self) -> float:
		return timestamp((self.state("bed_temperature") or {}).get("last_changed"))

	@property
	def changed(self) -> float:
		fields=("bed_temperature","target_bed_temperature","print_status","print_error","print_error_reason",*PROGRESS_FIELDS)
		entities={self.config.entities.get(field,"") for field in fields} | set(self.config.telemetry)
		return max(
			(timestamp(state.get("last_changed")) for key,state in self.states.items() if key in entities and value(state)),
			default=0,
		)

	@property
	def error(self) -> str | None:
		"""None means at least one configured source is unknown and no error is proven."""
		sources={
			field:str((self.state(field) or {}).get("state","")).strip()
			for field in ("print_error_reason","print_error") if self.config.entities.get(field)
		}
		errors=[code for code in sources.values() if code.lower() not in (MISSING | NO_ERROR)]
		specific=next((code for code in errors if code.lower() not in GENERIC),"")
		if specific:
			return specific
		if errors or self.status in {"error","failed"}:
			return errors[0] if errors else "error"
		if sources.get("print_error_reason","").lower() == "unknown" and sources.get("print_error","").lower() in NO_ERROR:
			return ""
		return None if any(code.lower() in MISSING_ERROR for code in sources.values()) else ""

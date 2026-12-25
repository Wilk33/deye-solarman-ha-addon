from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any


LOG=logging.getLogger(__name__)
ENTITY_FIELDS=(
	"print_status","task_id","file_name","bed_temperature","target_bed_temperature",
	"print_error_reason","print_error",
)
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

	@classmethod
	def from_options(cls,options: dict[str,Any]) -> Config:
		entities={field: str(options.get(field) or "").strip() for field in ENTITY_FIELDS}
		missing=[field for field in REQUIRED_FIELDS if not entities[field]]
		if not any(entities[field] for field in ("task_id","file_name")):
			missing.append("task_id lub file_name")
		if missing:
			raise ValueError("Uzupełnij opcje "+", ".join(missing))
		telemetry=tuple(dict.fromkeys(str(item).strip() for item in options.get("telemetry_entities",[])))
		targets=tuple(dict.fromkeys(str(item).strip() for item in options.get("notification_targets",[])))
		if any(not ENTITY_ID.fullmatch(entity) for entity in (*filter(None,entities.values()),*telemetry)):
			raise ValueError("Opcje encji muszą zawierać identyfikatory w formacie domena.nazwa")
		mapped=[entity for entity in entities.values() if entity]
		if len(mapped) != len(set(mapped)):
			raise ValueError("Każde pole encji CC2 musi wskazywać inną encję")
		if not targets or any(not NOTIFY_ACTION.fullmatch(target) for target in targets):
			raise ValueError("Ustaw co najmniej jedną akcję notify.mobile_app_... w notification_targets")
		if not (entities["print_error"] or entities["print_error_reason"]):
			LOG.warning("Brak encji błędów. Aplikacja będzie widziała tylko Print Status = error.")
		return cls(
			entities,telemetry,targets,float(options.get("cooling_threshold_c",30)),
			int(options.get("stale_after_seconds",120)),int(options.get("offline_alert_after_seconds",300)),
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
		fields=("bed_temperature","target_bed_temperature","print_status","print_error","print_error_reason")
		entities={self.config.entities.get(field,"") for field in fields} | set(self.config.telemetry)
		return max(
			(timestamp(state.get("last_changed")) for key,state in self.states.items() if key in entities and value(state)),
			default=0,
		)

	@property
	def error(self) -> str | None:
		"""None means at least one configured source is unknown and no error is proven."""
		sources=[
			str((self.state(field) or {}).get("state","")).strip()
			for field in ("print_error_reason","print_error") if self.config.entities.get(field)
		]
		errors=[code for code in sources if code.lower() not in (MISSING | NO_ERROR)]
		specific=next((code for code in errors if code.lower() not in GENERIC),"")
		if specific:
			return specific
		if errors or self.status == "error":
			return errors[0] if errors else "error"
		return None if any(code.lower() in MISSING_ERROR for code in sources) else ""

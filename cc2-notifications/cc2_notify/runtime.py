from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import aiohttp

from .model import ACTIVE,CANCELED,PROGRESS_FIELDS,Config,Reading,timestamp,value
from .monitor import HA_NOTIFICATION,FanCommand,Monitor


LOG=logging.getLogger(__name__)
CORE_WS="ws://supervisor/core/websocket"
CORE_REST="http://supervisor/core/api"
SCAN_INTERVAL=0.75
PING_INTERVAL=15
TIMEOUT=8
FAN_RETRY_SECONDS=10


class ProtocolError(Exception):
	pass


class HomeAssistant:
	def __init__(self,config: Config,monitor: Monitor,token: str) -> None:
		self.config=config
		self.monitor=monitor
		self.token=token
		self.watched=config.watched | monitor.fan_entities
		self.headers={"Authorization":f"Bearer {token}"}
		self.progress_entities={config.entities.get(field) for field in PROGRESS_FIELDS}

	@staticmethod
	async def _read(socket: aiohttp.ClientWebSocketResponse) -> dict[str,Any]:
		frame=await socket.receive()
		if frame.type != aiohttp.WSMsgType.TEXT:
			raise ProtocolError(f"WebSocket zakończył odbiór ({frame.type.name})")
		msg=json.loads(frame.data)
		if not isinstance(msg,dict):
			raise ProtocolError("Nieprawidłowa odpowiedź WebSocket")
		return msg

	@staticmethod
	def _event(message: dict[str,Any]) -> dict[str,Any] | None:
		event=message.get("event") or {}
		return event.get("data") if event.get("event_type") == "state_changed" else None

	def _apply(self,states: dict[str,dict[str,Any]],event: dict[str,Any],now: float) -> None:
		entity=event.get("entity_id")
		if entity not in self.watched:
			return
		previous=states.get(entity)
		current=event.get("new_state")
		previous_time=timestamp((previous or {}).get("last_updated"))
		event_time=timestamp((current or event.get("old_state") or {}).get("last_updated"))
		if isinstance(current,dict) and event_time <= previous_time:
			return
		if current is None and event_time < previous_time:
			return
		if entity == self.config.entities["print_status"] and value(previous) != value(current):
			if value(previous).lower() in (ACTIVE | CANCELED | {"complete","error"}):
				# Preserve a short print-status transition before applying the next one.
				self.monitor.update(Reading(states,self.config),now,job_only=True)
			self.monitor.observe_print_status(value(current).lower())
		if current is None:
			states.pop(entity,None)
		else:
			states[entity]=current
		self.monitor.invalidate_controls()
		if entity in self.progress_entities:
			reading=Reading(states,self.config)
			if reading.status == "printing" and reading.final_layers_at(0):
				self.monitor.update(reading,now,job_only=True)

	async def _bootstrap(self,socket: aiohttp.ClientWebSocketResponse) -> dict[str,dict[str,Any]]:
		async with asyncio.timeout(TIMEOUT):
			if (await self._read(socket)).get("type") != "auth_required":
				raise ProtocolError("Home Assistant nie rozpoczął uwierzytelnienia")
			await socket.send_json({"type":"auth","access_token":self.token})
			if (await self._read(socket)).get("type") != "auth_ok":
				raise ProtocolError("Home Assistant odrzucił token dodatku")
			await socket.send_json({"id":1,"type":"subscribe_events","event_type":"state_changed"})
			await socket.send_json({"id":2,"type":"get_states"})
			states=None
			subscribed=False
			events=[]
			while not subscribed or states is None:
				message=await self._read(socket)
				if message.get("type") == "result":
					if not message.get("success"):
						raise ProtocolError(f"HA odrzucił polecenie WebSocket {message.get('id')}")
					if message.get("id") == 1:
						subscribed=True
					elif message.get("id") == 2:
						states={
							state["entity_id"]:state for state in message["result"]
							if state["entity_id"] in self.watched
						}
				elif event:=self._event(message):
					if event.get("entity_id") in self.watched:
						events.append(event)
			for event in events:
				self._apply(states,event,time.time())
		missing=self.watched-states.keys()
		if missing:
			LOG.warning("HA nie zwrócił encji: %s",", ".join(sorted(missing)))
		return states

	async def _listen(self,socket: aiohttp.ClientWebSocketResponse,states: dict[str,dict[str,Any]]) -> None:
		loop=asyncio.get_running_loop()
		next_scan=loop.time()+SCAN_INTERVAL
		next_ping=loop.time()+PING_INTERVAL
		ping_deadline=None
		ping_id=2
		while True:
			now=loop.time()
			if ping_deadline is not None and now >= ping_deadline:
				raise ProtocolError("Home Assistant nie odpowiedział na ping")
			if now >= next_ping:
				ping_id+=1
				await asyncio.wait_for(socket.send_json({"id":ping_id,"type":"ping"}),TIMEOUT)
				ping_deadline=loop.time()+TIMEOUT
				next_ping=loop.time()+PING_INTERVAL
			if now >= next_scan:
				self.monitor.update(Reading(states,self.config),time.time())
				next_scan=loop.time()+SCAN_INTERVAL
			deadline=min(next_scan,next_ping,ping_deadline or next_ping)
			try:
				message=await asyncio.wait_for(self._read(socket),max(0.001,deadline-loop.time()))
			except TimeoutError:
				continue
			if message.get("type") == "pong" and message.get("id") == ping_id:
				ping_deadline=None
			elif event:=self._event(message):
				self._apply(states,event,time.time())

	async def watch(self,session: aiohttp.ClientSession) -> None:
		delay=2
		while True:
			try:
				async with session.ws_connect(
					CORE_WS,timeout=aiohttp.ClientWSTimeout(ws_close=3),max_msg_size=16*1024*1024,
				) as socket:
					states=await self._bootstrap(socket)
					self.monitor.observe_print_status(Reading(states,self.config).status)
					LOG.info("Połączono z Home Assistant i pobrano stany CC2")
					delay=2
					await self._listen(socket,states)
			except (ProtocolError,aiohttp.ClientError,OSError,TimeoutError,ValueError) as error:
				LOG.warning("Przerwa komunikacji z HA: %s. Ponowienie za %s s.",error,delay)
				self.monitor.update(None,time.time())
				await asyncio.sleep(delay)
				delay=min(delay*2,30)

	async def _call_service(
		self,session: aiohttp.ClientSession,domain: str,action: str,payload: dict[str,Any],
	) -> None:
		async with session.post(f"{CORE_REST}/services/{domain}/{action}",headers=self.headers,
		                        json=payload,allow_redirects=False) as response:
			if not 200 <= response.status < 300:
				raise ProtocolError(f"HTTP {response.status}")
			await response.read()

	async def dispatch(self,session: aiohttp.ClientSession) -> None:
		while True:
			rows=self.monitor.due(time.time())
			if not rows:
				await asyncio.sleep(0.5)
				continue
			row=rows[0]
			if row["kind"] == "cooling" and not self.monitor.cooling_safe:
				continue
			domain,action=row["target"].split(".",1)
			payload={"title":row["title"],"message":row["message"]}
			if row["target"] == HA_NOTIFICATION:
				payload["notification_id"]=row["tag"]
			else:
				payload["data"]={"tag":row["tag"]}
			try:
				await self._call_service(session,domain,action,payload)
			except (ProtocolError,aiohttp.ClientError,OSError,TimeoutError) as error:
				self.monitor.delivery(row,time.time(),sent=False)
				LOG.warning("Powiadomienie %s dla %s zostaje w kolejce: %s",row["kind"],row["target"],error)
			else:
				self.monitor.delivery(row,time.time(),sent=True)
				LOG.info("Home Assistant przyjął powiadomienie %s dla %s",row["kind"],row["target"])

	async def control_fans(self,session: aiohttp.ClientSession) -> None:
		retry: dict[str,tuple[FanCommand,float]]={}
		while True:
			now=time.monotonic()
			command=None
			for candidate in self.monitor.fan_commands.values():
				previous=retry.get(candidate.entity_id)
				if not previous or previous[0] != candidate or now >= previous[1]:
					command=candidate
					break
			if command is None:
				await asyncio.sleep(0.5)
				continue
			payload: dict[str,Any]={"entity_id":command.entity_id}
			action="turn_off"
			if command.percentage:
				action="set_percentage"
				payload["percentage"]=command.percentage
			try:
				await self._call_service(session,"fan",action,payload)
			except (ProtocolError,aiohttp.ClientError,OSError,TimeoutError) as error:
				LOG.warning("Sterowanie %s (%s%%) będzie ponowione: %s",command.entity_id,command.percentage,error)
			else:
				if command.percentage == 0:
					self.monitor.fan_stop_sent(command)
				LOG.info("HA przyjął zmianę prędkości %s na %s%%",command.entity_id,command.percentage)
			retry[command.entity_id]=(command,time.monotonic()+FAN_RETRY_SECONDS)


async def run(config: Config,monitor: Monitor,token: str) -> None:
	client=HomeAssistant(config,monitor,token)
	async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=TIMEOUT)) as session:
		async with asyncio.TaskGroup() as tasks:
			tasks.create_task(client.watch(session))
			tasks.create_task(client.dispatch(session))
			if monitor.fan_entities:
				tasks.create_task(client.control_fans(session))

from typing import Set, List, Optional, TYPE_CHECKING
from uuid import UUID
import asyncio
import json
import re

from aiohttp import ClientSession, ClientTimeout
from aiohttp.web import Request, Response
import attr

from mautrix.types import (RoomID, EventType, StateEvent, Membership, SerializerError,
                           TextMessageEventContent, MessageType, Format)
from mautrix.util.formatter import parse_html
from maubot.handlers import web, event

from .api.types import LinearEvent, LinearEventType, EventAction, LINEAR_ENUMS
from .util.template import TemplateManager, TemplateNotFound, TemplateUtil

if TYPE_CHECKING:
    from .bot import LinearBot

LINEAR_IPS_URL = "https://linear.app/.well-known/appspecific/app.linear.ips.json"
# Fallback copy of Linear's published outbound IPs (https://linear.app/docs/security), Dec 2026
DEFAULT_LINEAR_IPS = frozenset({
    "34.134.222.122", "34.140.253.14", "34.185.239.137", "34.186.126.124", "34.38.87.206",
    "34.48.40.158", "34.60.255.158", "34.62.119.29", "35.196.141.51", "35.222.25.142",
    "35.231.147.226", "35.236.218.67", "35.243.134.228", "35.246.206.27", "35.246.210.220",
})
LINEAR_IPS_REFRESH_INTERVAL = 6 * 60 * 60

spaces = re.compile(" +")
space = " "

class LinearWebhook:
    bot: 'LinearBot'
    secret: str
    task_list: List[asyncio.Task]
    joined_rooms: Set[RoomID]
    handled_webhooks: Set[str]
    ignore_uuids: Set[UUID]
    messages: TemplateManager
    release_label_ids: Set[UUID]
    linear_ips: Set[str]
    _ip_refresh_task: Optional[asyncio.Task]

    # templates: TemplateManager

    def __init__(self, bot: 'LinearBot') -> None:
        self.bot = bot
        self.log = self.bot.log.getChild("webhook")
        self.task_list = []
        self.joined_rooms = set()
        self.handled_webhooks = set()
        self.ignore_uuids = set()
        self.release_label_ids = set()
        self.linear_ips = set(DEFAULT_LINEAR_IPS)
        self._ip_refresh_task = None

        self.messages = TemplateManager(self.bot.loader, "templates/messages")
        # self.templates = TemplateManager(self.bot.loader, "templates/mixins")

    async def start(self) -> 'LinearWebhook':
        self.joined_rooms = set(await self.bot.client.get_joined_rooms())
        self._ip_refresh_task = asyncio.create_task(self._refresh_linear_ips_loop())
        return self

    async def _fetch_linear_ips(self) -> None:
        async with ClientSession(timeout=ClientTimeout(total=30)) as sess:
            async with sess.get(LINEAR_IPS_URL) as resp:
                resp.raise_for_status()
                data = await resp.json(content_type=None)
        ips = {ip.split("/", 1)[0] for ip in data.get("ips", []) if isinstance(ip, str)}
        if ips:
            # Never drop the fallback IPs, so a bad fetch can't lock Linear out
            self.linear_ips = ips | DEFAULT_LINEAR_IPS
            self.log.debug(f"Loaded {len(self.linear_ips)} Linear source IPs")

    async def _refresh_linear_ips_loop(self) -> None:
        while True:
            try:
                await self._fetch_linear_ips()
            except Exception:
                self.log.warning("Failed to refresh Linear source IPs", exc_info=True)
            await asyncio.sleep(LINEAR_IPS_REFRESH_INTERVAL)

    async def stop(self) -> None:
        if self._ip_refresh_task:
            self._ip_refresh_task.cancel()
        if self.task_list:
            await asyncio.wait(self.task_list, timeout=1)

    async def handle_webhook(self, room_id: Optional[RoomID], release_room_id: Optional[RoomID],
                             evt: LinearEvent) -> None:
        if evt.data.id in self.ignore_uuids:
            self.log.debug(f"Dropping webhook for {evt.type} {evt.data.id}"
                           " that was marked to be ignored")
            self.ignore_uuids.remove(evt.data.id)
            return
        if evt.type == LinearEventType.ISSUE_LABEL and evt.action == EventAction.CREATE:
            self.bot.labels.put(evt.data.team_id, evt.data.name, evt.data.id)

        template_name = f"{evt.type.name.lower()}_{evt.action.name.lower()}"
        try:
            tpl = self.messages[template_name]
        except TemplateNotFound:
            self.log.debug(f"Unhandled {evt.type} {evt.action} from Linear")
            return

        aborted = False

        def abort() -> None:
            nonlocal aborted
            aborted = True

        if len(evt.data.get("description", "")) > 30000:
            evt.data.description = evt.data.description[:30000] + "\n\n[long description cut off]"

        args = {
            **attr.asdict(evt, recurse=False),
            **LINEAR_ENUMS,
            "abort": abort,
            "util": TemplateUtil,
            "cli": self.bot.linear_bot,
        }

        # args["templates"] = self.templates.proxy(args)

        html = await tpl.render_async(**args)
        if not html or aborted:
            return
        content = TextMessageEventContent(
            msgtype=MessageType.NOTICE,
            format=Format.HTML,
            formatted_body=html,
            body=await parse_html(html.strip()),
        )
        if len(content.formatted_body) + len(content.body) > 50000:
            content.body = content.body[:200]

        content["m.mentions"] = {}
        content["com.beeper.linear.webhook"] = {
            "type": evt.type.value,
            "action": evt.action.value,
            "data": await evt.data.get_meta(client=self.bot.linear_bot),
        }
        if evt.actor and evt.actor.name:
            mxc = ""
            if evt.actor.avatar_url:
                try:
                    mxc = await self.bot.avatars.get_mxc(evt.actor.avatar_url)
                except Exception:
                    self.log.warning("Failed to get avatar URL", exc_info=True)
            content["com.beeper.per_message_profile"] = {
                "id": str(evt.actor.id),
                "displayname": evt.actor.name,
                "avatar_url": mxc,
            }
        content["com.beeper.linkpreviews"] = []
        if evt.url:
            content.external_url = evt.url
        query = {"ts": int(evt.created_at.timestamp() * 1000)}

        if room_id is not None:
            await self.bot.client.send_message(room_id, content, query_params=query)

        # Only post in the release room if the issue has one of the release labels
        if release_room_id is not None:
            issue_id = getattr(evt.data, 'issue_id', None)
            if issue_id is not None:
                label_ids = await self.bot.linear_bot.get_issue_labels(issue_id)
                if set(label_ids) & self.release_label_ids:
                    await self.bot.client.send_message(release_room_id, content, query_params=query)

    async def _try_handle_webhook(self, delivery_id: UUID, room_id: Optional[RoomID], release_room_id: Optional[RoomID],
                                  evt: LinearEvent
                                  ) -> None:
        try:
            await self.handle_webhook(room_id, release_room_id, evt)
        except Exception:
            self.log.exception(f"Error handling webhook {delivery_id}")
        finally:
            try:
                task = asyncio.current_task()
                self.task_list.remove(task)
            except RuntimeError:
                pass

    @web.post("/webhooks")
    async def webhook(self, request: Request) -> Response:
        if request.headers.get("X-Forwarded-For") not in self.linear_ips:
            return Response(status=401, text="401: Unauthorized\nUnrecognized source IP\n")
        if request.url.query.get("secret") != self.secret:
            return Response(status=401, text="401: Unauthorized\n"
                                             "Missing or incorrect `secret` query parameter\n")
        try:
            room_id = RoomID(request.url.query["room_id"])
        except KeyError:
            room_id = None

        if room_id is not None and room_id not in self.joined_rooms:
            return Response(text=f"403: Forbidden\nThe bot is not in the room {room_id}. "
                                 f"Please invite {self.bot.client.mxid} to the room.\n",
                            status=403)

        try:
            release_room_id = RoomID(request.url.query["release_room_id"])
        except KeyError:
            release_room_id = None

        if release_room_id is not None and release_room_id not in self.joined_rooms:
            return Response(text=f"403: Forbidden\nThe bot is not in the room {release_room_id}. "
                                 f"Please invite {self.bot.client.mxid} to the room.\n",
                            status=403)

        try:
            delivery_id = UUID(request.headers["Linear-Delivery"])
        except (KeyError, ValueError):
            self.log.debug("Ignoring delivery with invalid delivery ID %s",
                           request.headers.getone("Linear-Delivery", "(not specified)"))
            return Response(status=400, text="400: Bad Request\n"
                                             "`Linear-Delivery` header missing or not an UUID\n")
        try:
            body = await request.json()
        except json.JSONDecodeError as e:
            self.log.debug(f"Ignoring delivery {delivery_id} with bad JSON: {e}")
            return Response(status=406, text="400: Bad Request\nBody is not valid JSON\n",
                            headers={"Accept": "application/json"})
        delivery_id_merged = f"{delivery_id}/{room_id}"
        if delivery_id_merged in self.handled_webhooks:
            self.log.debug(f"Ignoring duplicate delivery {delivery_id_merged}")
            return Response(status=200, text="200: OK\n"
                                             "Delivery ID was already handled, webhook ignored.\n")
        self.handled_webhooks.add(delivery_id_merged)
        self.log.trace("Webhook content: %s", body)
        try:
            evt = LinearEvent.deserialize(body)
        except SerializerError as e:
            self.log.warning(f"Failed to deserialize linear event in {delivery_id}: {e}")
            self.log.debug("Errored data: %s", body)
            return Response(status=200, text="200: OK\n"
                                             "Failed to validate schema, webhook ignored.\n")
        try:
            self.log.debug("Unrecognized data in event %s: %s", delivery_id,
                           evt.data.unrecognized_)
            self.log.debug("Recognized data in %s: %s", delivery_id, evt)
        except AttributeError:
            self.log.trace("Received event %s: %s", delivery_id, evt)
        task = asyncio.create_task(self._try_handle_webhook(delivery_id, room_id, release_room_id, evt))
        self.task_list.append(task)
        return Response(status=202, text="202: Accepted\nWebhook processing started.\n")

    @event.on(EventType.ROOM_MEMBER)
    async def member_handler(self, evt: StateEvent) -> None:
        if evt.state_key != self.bot.client.mxid:
            return

        if evt.content.membership in (Membership.LEAVE, Membership.BAN):
            self.joined_rooms.remove(evt.room_id)
        if evt.content.membership == Membership.JOIN:
            self.joined_rooms.add(evt.room_id)

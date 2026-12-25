# SPDX-License-Identifier: BSD-3-Clause
"""The core logic of the client."""

import asyncio
import collections
import contextlib
import logging
import random
import secrets
import socket
import ssl
import time
import types
import typing

from mqtt5 import (
    ConnAckPacket,
    ConnAckReasonCode,
    ConnectPacket,
    DisconnectPacket,
    DisconnectReasonCode,
    Packet,
    PingReqPacket,
    PingRespPacket,
    PubAckPacket,
    PubAckReasonCode,
    PubCompPacket,
    PubCompReasonCode,
    PublishPacket,
    PubRecPacket,
    PubRecReasonCode,
    PubRelPacket,
    PubRelReasonCode,
    QoS,
    SubAckPacket,
    SubAckReasonCode,
    SubscribePacket,
    TopicFilter,
    UnsubAckPacket,
    UnsubAckReasonCode,
    UnsubscribePacket,
    Will,
    read,
)

from aiomqtt._exceptions import ConnectError, NegativeAckError, ProtocolError

T = typing.TypeVar("T")

if typing.TYPE_CHECKING:
    # These allow type checkers to narrow the packet ID based on the QoS. All PUBLISH
    # packets are typed as mqtt5.PublishPacket at runtime.
    class PublishPacketAtMostOnce(PublishPacket):
        qos: typing.Literal[QoS.AT_MOST_ONCE]
        packet_id: None

    class PublishPacketAtLeastOnce(PublishPacket):
        qos: typing.Literal[QoS.AT_LEAST_ONCE]
        packet_id: int

    class PublishPacketExactlyOnce(PublishPacket):
        qos: typing.Literal[QoS.EXACTLY_ONCE]
        packet_id: int

    Message: typing.TypeAlias = (
        PublishPacketAtMostOnce
        | PublishPacketAtLeastOnce
        | PublishPacketExactlyOnce
        | PubRelPacket
    )


class _SlidingWindowBuffer:
    """Fixed-size buffer that compacts by sliding the active data to the beginning.

    Args:
        size: Maximum buffer size in bytes.
    """

    def __init__(self, size: int) -> None:
        self.buffer = bytearray(size)
        self.view = memoryview(self.buffer)
        self.left = 0
        self.right = 0

    def clear(self) -> None:
        """Discard all buffered data."""
        self.left = self.right = 0

    def write(self, data: bytes) -> None:
        """Write data to buffer, compacting if necessary.

        Args:
            data: Bytes to write.
        """
        if len(data) > len(self.buffer) - self.right + self.left:
            msg = "Buffer overflow"
            raise RuntimeError(msg)
        if len(data) > len(self.buffer) - self.right:
            self.buffer[: self.right - self.left] = self.buffer[self.left : self.right]
            self.right = self.right - self.left
            self.left = 0
        self.buffer[self.right : self.right + len(data)] = data
        self.right += len(data)


class Client:
    """Asynchronous context manager for the connection to the MQTT broker.

    Args:
        hostname: The broker's hostname or IP address. Must not be set together
            with ``unix_socket``.
        port: The broker's network port.
        unix_socket: The path to the broker's Unix domain socket. Must not be set
            together with ``hostname``.
        identifier: Client identifier (auto-generated if None). The broker might
            override this value.
        logger: Optional logger to override the default logger.
        ssl_context: SSL context for TLS encryption. If None, the connection is
            unencrypted.
        username: The username to authenticate with.
        password: The password to authenticate with. This field is called password, but
            it can be used to carry any binary credential information.
        clean_start: If True, the broker discards any existing session associated with
            the client identifier and creates a new session. If False, the broker
            resumes the existing session. If no session is available, then the broker
            creates a new session.
        session_expiry_interval: The time for the session to expire in seconds.
        will: The will message to publish if the client disconnects unexpectedly.
        keep_alive: The keep alive interval in seconds. The broker might override this
            value.
        authentication_method: The name of the authentication method used for extended
            authentication.
        authentication_data: The contents of this data are defined by the authentication
            method.
        request_problem_info: If False, the broker must not send a reason string or user
            properties on any packet other than PUBLISH, CONNACK, or DISCONNECT. If
            True, the broker may return a reason string or user properties on any packet
            where it is allowed.
        request_response_info: If False, the broker must not return response information
            in the CONNACK packet. If True, the broker may return response information.
        receive_max: The maximum number of unacknowledged PUBLISH packets with QoS=1 and
            QoS=2 that the broker may send to the client.
        topic_alias_max: The maximum number of topic aliases that the broker may use
            when sending PUBLISH packets.
        max_packet_size: The maximum size of a packet in bytes that we want to accept.
            If None, there is no limit beyond limitations in the protocol.
        user_properties: Name/value pairs to send with the packet. The meaning of these
            properties is not defined by the specification. The same name is allowed to
            appear more than once. The order is preserved.
    """

    def __init__(
        self,
        *,
        hostname: str | None = None,
        port: int = 1883,
        unix_socket: str | None = None,
        identifier: str | None = None,
        logger: logging.Logger | None = None,
        ssl_context: ssl.SSLContext | None = None,
        username: str | None = None,
        password: bytes | None = None,
        clean_start: bool = False,
        session_expiry_interval: int = 0,
        reconnect: bool = False,
        will: Will | None = None,
        keep_alive: int = 0,
        authentication_method: str | None = None,
        authentication_data: bytes | None = None,
        request_problem_info: bool = True,
        request_response_info: bool = False,
        receive_max: int = 65535,
        topic_alias_max: int = 0,
        max_packet_size: int | None = None,
        user_properties: list[tuple[str, str]] | None = None,
    ) -> None:
        if (hostname is None) == (unix_socket is None):
            msg = "Exactly one of hostname or unix_socket must be set"
            raise ValueError(msg)
        if unix_socket is not None and not hasattr(socket, "AF_UNIX"):
            msg = "Unix domain sockets are not supported on this platform"
            raise OSError(msg)
        self._hostname = hostname
        self._port = port
        self._unix_socket = unix_socket
        self._endpoint = (
            unix_socket if unix_socket is not None else f"{hostname}:{port}"
        )
        self.identifier = (
            identifier if identifier is not None else f"aiomqtt-{secrets.token_hex(2)}"
        )
        if logger is None:
            logger = logging.getLogger("aiomqtt")
            logger.setLevel(logging.WARNING)
        self._logger = logger
        self._ssl_context = ssl_context
        self._username = username
        self._password = password
        self._clean_start = clean_start
        self._session_expiry_interval = session_expiry_interval
        self._reconnect = reconnect
        self._will = will
        self._keep_alive = keep_alive
        self._authentication_method = authentication_method
        self._authentication_data = authentication_data
        self._request_problem_info = request_problem_info
        self._request_response_info = request_response_info
        self._receive_max = receive_max
        self._topic_alias_max = topic_alias_max
        self._max_packet_size = max_packet_size
        self._user_properties = user_properties
        # Network settings
        self._buffer_in = _SlidingWindowBuffer(size=2**24)
        self._reader: asyncio.StreamReader
        self._writer: asyncio.StreamWriter
        # Connection status
        self._connected: asyncio.Future[ConnAckPacket] = asyncio.Future()
        self._disconnected: asyncio.Future[None]
        self._context_lock = asyncio.Lock()
        self._disconnection_lock = asyncio.Lock()
        # Message management
        self._getters: collections.deque[
            asyncio.Future[PublishPacket | PubRelPacket]
        ] = collections.deque()
        self._queue: collections.deque[PublishPacket | PubRelPacket] = (
            collections.deque()
        )
        self._pending_pubacks: dict[int, asyncio.Future[PubAckPacket]] = {}
        self._pending_pubrecs: dict[int, asyncio.Future[PubRecPacket]] = {}
        self._pending_pubcomps: dict[int, asyncio.Future[PubCompPacket]] = {}
        self._pending_subacks: dict[int, asyncio.Future[SubAckPacket]] = {}
        self._pending_unsubacks: dict[int, asyncio.Future[UnsubAckPacket]] = {}
        self._pending_pingresp: asyncio.Future[PingRespPacket]
        self._packet_ids = self._packet_id_generator()
        self._send_semaphore: asyncio.BoundedSemaphore
        self._most_recent_packet_sent_time: float

    async def __aenter__(self) -> typing.Self:
        if self._context_lock.locked():
            msg = "The client context manager is reusable but not reentrant"
            raise RuntimeError(msg)
        await self._context_lock.acquire()
        try:
            await self._connect()
        except (ConnectError, ProtocolError, NegativeAckError, OSError):
            self._context_lock.release()
            raise
        # Start background tasks
        self._tasks = asyncio.create_task(
            self._run_background_tasks(), name=f"aiomqtt[{self.identifier}].background"
        )
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: types.TracebackType | None,
    ) -> None:
        if hasattr(self, "_tasks"):
            self._tasks.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._tasks
        reason_code = DisconnectReasonCode.NORMAL_DISCONNECTION
        # Disconnect with LWT if we exit the context manager with an exception
        if exc is not None and self._will is not None:
            reason_code = DisconnectReasonCode.DISCONNECT_WITH_WILL_MESSAGE
        await self._disconnect_and_close(reason_code=reason_code)
        # Release the reusability lock
        if self._context_lock.locked():
            self._context_lock.release()

    async def connected(self) -> ConnAckPacket:
        """Return CONNACK when the client (re-)connects."""
        return await self._connected

    async def disconnected(self) -> None:
        """Return when the client disconnects."""
        if not hasattr(self, "_disconnected"):
            return None
        return await self._disconnected

    async def _disconnected_or(self, fut: asyncio.Future[T]) -> T:
        if hasattr(self, "_disconnected"):
            await asyncio.wait(
                (fut, self._disconnected), return_when=asyncio.FIRST_COMPLETED
            )
            if fut.done():
                return fut.result()
        raise ConnectError(self._endpoint)

    async def _send(self, packet: Packet) -> None:
        if not hasattr(self, "_writer"):
            raise ConnectError(self._endpoint)
        data = packet.write()
        try:
            self._writer.write(data)
            await self._writer.drain()
        except OSError as exc:
            raise ConnectError(self._endpoint) from exc
        self._most_recent_packet_sent_time = time.monotonic()

    async def _receive(self) -> Packet:
        while True:
            try:
                packet, nbytes = read(
                    self._buffer_in.view[self._buffer_in.left : self._buffer_in.right]
                )
            except IndexError:  # Partial packet
                pass
            except ValueError as exc:
                await self._disconnect_and_close(
                    reason_code=DisconnectReasonCode.MALFORMED_PACKET
                )
                msg = "Received malformed packet"
                raise ProtocolError(msg) from exc
            else:
                self._buffer_in.left += nbytes
                return packet
            try:
                data = await self._reader.read(2**14)
            except OSError as exc:
                await self._close()
                raise ConnectError(self._endpoint) from exc
            if not data:  # Reached EOF
                await self._close()
                raise ConnectError(self._endpoint)
            self._buffer_in.write(data)

    async def _receive_loop(self) -> None:
        while True:
            try:
                packet = await self._receive()
            except (ConnectError, ProtocolError) as exc:
                self._logger.warning(str(exc))
                await self._connected
                continue
            self._logger.debug("Received packet of type: %s", type(packet).__name__)
            match packet:
                case PublishPacket():
                    if len(self._getters) == 0:
                        if packet.qos == QoS.AT_MOST_ONCE:
                            # Drop when no consumer is immediately available
                            self._logger.debug("Dropping QoS=0 PUBLISH")
                        else:
                            self._queue.append(packet)
                    else:
                        self._getters.popleft().set_result(packet)
                case PubAckPacket():
                    try:
                        self._pending_pubacks[packet.packet_id].set_result(packet)
                    except KeyError:
                        self._logger.warning("Received unsolicited PUBACK")
                    else:
                        self._send_semaphore.release()
                case PubRecPacket():
                    try:
                        self._pending_pubrecs[packet.packet_id].set_result(packet)
                    except KeyError:
                        self._logger.warning("Received unsolicited PUBREC")
                    else:
                        # The QoS=2 flow stops here; No PUBCOMP is coming after error
                        if packet.reason_code not in [
                            PubRecReasonCode.SUCCESS,
                            PubRecReasonCode.NO_MATCHING_SUBSCRIBERS,
                        ]:
                            self._send_semaphore.release()
                case PubRelPacket():
                    if len(self._getters) == 0:
                        self._queue.append(packet)
                    else:
                        self._getters.popleft().set_result(packet)
                case PubCompPacket():
                    try:
                        self._pending_pubcomps[packet.packet_id].set_result(packet)
                    except KeyError:
                        self._logger.warning("Received unsolicited PUBCOMP")
                    else:
                        self._send_semaphore.release()
                case SubAckPacket():
                    try:
                        self._pending_subacks[packet.packet_id].set_result(packet)
                    except KeyError:
                        self._logger.warning("Received unsolicited SUBACK")
                case UnsubAckPacket():
                    try:
                        self._pending_unsubacks[packet.packet_id].set_result(packet)
                    except KeyError:
                        self._logger.warning("Received unsolicited UNSUBACK")
                case PingRespPacket():
                    self._pending_pingresp.set_result(packet)
                case DisconnectPacket():
                    self._logger.warning(
                        "Received DisconnectPacket with reason code: %s",
                        packet.reason_code.name,
                    )
                    await self._close()
                    await self._connected
                case _:
                    self._logger.error(
                        "Received packet of unexpected type: %s", type(packet).__name__
                    )
                    await self._disconnect_and_close(
                        reason_code=DisconnectReasonCode.PROTOCOL_ERROR
                    )
                    await self._connected

    async def _pingreq_loop(self) -> None:
        while True:
            while (  # noqa: ASYNC110
                elapsed := time.monotonic() - self._most_recent_packet_sent_time
            ) < self._keep_alive:
                await asyncio.sleep(self._keep_alive - elapsed)
            try:
                async with asyncio.timeout(self._keep_alive / 2):
                    await self._pingreq()
            except ConnectError:
                await self._close()
                await self._connected
            except TimeoutError:
                self._logger.warning("PINGREQ timed out")
                await self._disconnect_and_close(
                    reason_code=DisconnectReasonCode.KEEP_ALIVE_TIMEOUT
                )
                await self._connected

    async def _reconnect_loop(self) -> None:
        while True:
            await self._disconnected
            attempt = 0
            while True:
                delay = random.uniform(0, 1.5 ** min(10, attempt))  # noqa: S311
                attempt += 1
                self._logger.info(
                    "Reconnecting in %.2f seconds (attempt %d)", delay, attempt
                )
                await asyncio.sleep(delay)
                try:
                    await self._connect()
                    self._logger.info("Reconnected to %s", self._endpoint)
                    break
                except (OSError, ConnectError, ProtocolError, NegativeAckError) as exc:
                    self._logger.warning("Failed to reconnect; %s", str(exc))

    async def _run_background_tasks(self) -> None:
        async with asyncio.TaskGroup() as tg:
            tg.create_task(
                self._receive_loop(), name=f"aiomqtt[{self.identifier}].receive_loop"
            )
            if self._keep_alive > 0:
                tg.create_task(
                    self._pingreq_loop(),
                    name=f"aiomqtt[{self.identifier}].pingreq_loop",
                )
            if self._reconnect:
                tg.create_task(
                    self._reconnect_loop(),
                    name=f"aiomqtt[{self.identifier}].reconnect_loop",
                )

    async def messages(self) -> typing.AsyncIterator["Message"]:
        """Iterate over incoming PUBLISH and PUBREL packets."""
        while True:
            if len(self._queue) > 0:
                yield typing.cast("Message", self._queue.popleft())
                continue
            fut: asyncio.Future[PublishPacket | PubRelPacket] = asyncio.Future()
            self._getters.append(fut)
            try:
                # Wait until we either have a message or disconnect
                packet = await self._disconnected_or(fut)
            except BaseException:
                if not fut.done():
                    # The consumer may have been removed by disconnection already
                    with contextlib.suppress(ValueError):
                        self._getters.remove(fut)
                # Pass on the message if it's already available
                else:
                    packet = fut.result()
                    if len(self._getters) > 0:
                        self._getters.popleft().set_result(packet)
                    elif (
                        isinstance(packet, PublishPacket)
                        and packet.qos == QoS.AT_MOST_ONCE
                    ):
                        # Drop when no consumer is immediately available
                        self._logger.debug("Dropping QoS=0 PUBLISH")
                    else:
                        self._queue.appendleft(packet)
                raise
            # Yield outside of the try block to not requeue dispatched messages
            yield typing.cast("Message", packet)

    def _packet_id_generator(self) -> typing.Iterator[int]:
        packet_id = 1
        while True:
            yield packet_id
            packet_id = packet_id % (2**16 - 1) + 1

    @property
    def packet_ids(self) -> typing.Iterator[int]:
        return self._packet_ids

    async def _connect(self) -> None:
        if self._unix_socket is not None:
            self._reader, self._writer = await asyncio.open_unix_connection(  # type: ignore[attr-defined, unused-ignore]
                path=self._unix_socket, ssl=self._ssl_context
            )
        else:
            self._reader, self._writer = await asyncio.open_connection(
                host=self._hostname, port=self._port, ssl=self._ssl_context
            )
        try:
            await self._send(
                ConnectPacket(
                    client_id=self.identifier,
                    username=self._username,
                    password=self._password,
                    clean_start=self._clean_start,
                    will=self._will,
                    keep_alive=self._keep_alive,
                    session_expiry_interval=self._session_expiry_interval,
                    authentication_method=self._authentication_method,
                    authentication_data=self._authentication_data,
                    request_problem_info=self._request_problem_info,
                    request_response_info=self._request_response_info,
                    receive_max=self._receive_max,
                    topic_alias_max=self._topic_alias_max,
                    max_packet_size=self._max_packet_size,
                    user_properties=self._user_properties,
                )
            )
            # Wait for CONNACK
            packet = await self._receive()
            if not isinstance(packet, ConnAckPacket):
                with contextlib.suppress(ConnectError):
                    await self._disconnect(
                        reason_code=DisconnectReasonCode.PROTOCOL_ERROR
                    )
                msg = f"Received packet of unexpected type: {type(packet).__name__}"
                raise ProtocolError(msg)  # noqa: TRY301
            if packet.reason_code != ConnAckReasonCode.SUCCESS:
                raise NegativeAckError(packet)  # noqa: TRY301
        except BaseException:
            with contextlib.suppress(OSError):
                self._writer.close()
                await self._writer.wait_closed()
            self._buffer_in.clear()
            raise
        if packet.assigned_client_id is not None:
            self._logger.info("Broker set client id: %s", packet.assigned_client_id)
            self.identifier = packet.assigned_client_id
        if packet.server_keep_alive is not None:
            self._logger.info("Broker set keep alive: %d", packet.server_keep_alive)
            self._keep_alive = packet.server_keep_alive
        self._send_semaphore = asyncio.BoundedSemaphore(packet.receive_max)
        self._connected.set_result(packet)
        self._disconnected = asyncio.Future()

    @typing.overload
    async def publish(
        self,
        topic: str,
        payload: bytes,
        *,
        qos: typing.Literal[QoS.AT_MOST_ONCE] = ...,
        retain: bool = ...,
        message_expiry_interval: int | None = ...,
        content_type: str | None = ...,
        response_topic: str | None = ...,
        correlation_data: bytes | None = ...,
        user_properties: list[tuple[str, str]] | None = ...,
    ) -> None: ...

    @typing.overload
    async def publish(
        self,
        topic: str,
        payload: bytes,
        *,
        qos: typing.Literal[QoS.AT_LEAST_ONCE] = ...,
        packet_id: int,
        duplicate: bool = ...,
        retain: bool = ...,
        message_expiry_interval: int | None = ...,
        content_type: str | None = ...,
        response_topic: str | None = ...,
        correlation_data: bytes | None = ...,
        user_properties: list[tuple[str, str]] | None = ...,
    ) -> PubAckPacket: ...

    @typing.overload
    async def publish(
        self,
        topic: str,
        payload: bytes,
        *,
        qos: typing.Literal[QoS.EXACTLY_ONCE] = ...,
        packet_id: int,
        duplicate: bool = ...,
        retain: bool = ...,
        message_expiry_interval: int | None = ...,
        content_type: str | None = ...,
        response_topic: str | None = ...,
        correlation_data: bytes | None = ...,
        user_properties: list[tuple[str, str]] | None = ...,
    ) -> PubRecPacket: ...

    @typing.overload
    async def publish(
        self,
        topic: str,
        payload: bytes,
        *,
        qos: QoS = ...,
        packet_id: int | None = ...,
        duplicate: bool = ...,
        retain: bool = ...,
        message_expiry_interval: int | None = ...,
        content_type: str | None = ...,
        response_topic: str | None = ...,
        correlation_data: bytes | None = ...,
        user_properties: list[tuple[str, str]] | None = ...,
    ) -> PubAckPacket | PubRecPacket | None: ...

    async def publish(
        self,
        topic: str,
        payload: bytes,
        *,
        qos: QoS = QoS.AT_MOST_ONCE,
        packet_id: int | None = None,
        duplicate: bool = False,
        retain: bool = False,
        message_expiry_interval: int | None = None,
        content_type: str | None = None,
        response_topic: str | None = None,
        correlation_data: bytes | None = None,
        user_properties: list[tuple[str, str]] | None = None,
    ) -> PubAckPacket | PubRecPacket | None:
        """Publish a message.

        Args:
            topic: The topic to publish to.
            payload: The message payload as bytes.
            qos: The QoS of the message.
            packet_id: The packet identifier. Required for QoS=1 and QoS=2. Use
                ``next(client.packet_ids)`` to generate.
            duplicate: Whether this is a retransmission of an earlier PUBLISH.
            retain: Whether to retain the message. If True, any existing retained
                message for the topic will be replaced.
            message_expiry_interval: The lifetime of the message in seconds. When the
                expiry interval has passed, the message will no longer be delivered to
                any subscribers.
            content_type: Description of the content of the message. The specification
                does not dictate the format, but suggests using MIME types.
            response_topic: The topic to the subscriber should respond on in a
                request/response flow.
            correlation_data: Set by the publisher in a request/response flow to match
                responses to requests.
            user_properties: Name/value pairs to send with the packet. The meaning of
                these properties is not defined by the specification. The same name is
                allowed to appear more than once. The order is preserved.

        Returns:
            The PUBACK/PUBREC response from the broker (for QoS=1/QoS=2).
        """
        match qos:
            case QoS.AT_MOST_ONCE:
                await self._publish_at_most_once(
                    topic,
                    payload,
                    retain=retain,
                    message_expiry_interval=message_expiry_interval,
                    content_type=content_type,
                    response_topic=response_topic,
                    correlation_data=correlation_data,
                    user_properties=user_properties,
                )
                return None
            case QoS.AT_LEAST_ONCE:
                if packet_id is None:
                    msg = "Packet ID required for QoS=1 PUBLISH"
                    raise ValueError(msg)
                return await self._publish_at_least_once(
                    topic,
                    packet_id,
                    payload,
                    duplicate=duplicate,
                    retain=retain,
                    message_expiry_interval=message_expiry_interval,
                    content_type=content_type,
                    response_topic=response_topic,
                    correlation_data=correlation_data,
                    user_properties=user_properties,
                )
            case QoS.EXACTLY_ONCE:
                if packet_id is None:
                    msg = "Packet ID required for QoS=2 PUBLISH"
                    raise ValueError(msg)
                return await self._publish_exactly_once(
                    topic,
                    packet_id,
                    payload,
                    duplicate=duplicate,
                    retain=retain,
                    message_expiry_interval=message_expiry_interval,
                    content_type=content_type,
                    response_topic=response_topic,
                    correlation_data=correlation_data,
                    user_properties=user_properties,
                )

    async def _publish_at_most_once(
        self,
        topic: str,
        payload: bytes,
        *,
        retain: bool = False,
        message_expiry_interval: int | None = None,
        content_type: str | None = None,
        response_topic: str | None = None,
        correlation_data: bytes | None = None,
        user_properties: list[tuple[str, str]] | None = None,
    ) -> None:
        await self._send(
            PublishPacket(
                topic=topic,
                payload=payload,
                qos=QoS.AT_MOST_ONCE,
                retain=retain,
                message_expiry_interval=message_expiry_interval,
                content_type=content_type,
                response_topic=response_topic,
                correlation_data=correlation_data,
                user_properties=user_properties,
            )
        )

    async def _publish_at_least_once(
        self,
        topic: str,
        packet_id: int,
        payload: bytes,
        *,
        duplicate: bool = False,
        retain: bool = False,
        message_expiry_interval: int | None = None,
        content_type: str | None = None,
        response_topic: str | None = None,
        correlation_data: bytes | None = None,
        user_properties: list[tuple[str, str]] | None = None,
    ) -> PubAckPacket:
        if not hasattr(self, "_send_semaphore"):
            raise ConnectError(self._endpoint)
        await self._send_semaphore.acquire()
        self._pending_pubacks[packet_id] = asyncio.Future()
        try:
            await self._send(
                PublishPacket(
                    packet_id=packet_id,
                    topic=topic,
                    payload=payload,
                    qos=QoS.AT_LEAST_ONCE,
                    duplicate=duplicate,
                    retain=retain,
                    message_expiry_interval=message_expiry_interval,
                    content_type=content_type,
                    response_topic=response_topic,
                    correlation_data=correlation_data,
                    user_properties=user_properties,
                )
            )
            puback_packet = await self._disconnected_or(
                self._pending_pubacks[packet_id]
            )
        finally:
            del self._pending_pubacks[packet_id]
        if puback_packet.reason_code not in (
            PubAckReasonCode.SUCCESS,
            PubAckReasonCode.NO_MATCHING_SUBSCRIBERS,
        ):
            raise NegativeAckError(puback_packet)
        return puback_packet

    async def _publish_exactly_once(
        self,
        topic: str,
        packet_id: int,
        payload: bytes,
        *,
        duplicate: bool = False,
        retain: bool = False,
        message_expiry_interval: int | None = None,
        content_type: str | None = None,
        response_topic: str | None = None,
        correlation_data: bytes | None = None,
        user_properties: list[tuple[str, str]] | None = None,
    ) -> PubRecPacket:
        if not hasattr(self, "_send_semaphore"):
            raise ConnectError(self._endpoint)
        await self._send_semaphore.acquire()
        self._pending_pubrecs[packet_id] = asyncio.Future()
        try:
            await self._send(
                PublishPacket(
                    topic=topic,
                    payload=payload,
                    qos=QoS.EXACTLY_ONCE,
                    duplicate=duplicate,
                    retain=retain,
                    packet_id=packet_id,
                    message_expiry_interval=message_expiry_interval,
                    content_type=content_type,
                    response_topic=response_topic,
                    correlation_data=correlation_data,
                    user_properties=user_properties,
                )
            )
            pubrec_packet = await self._disconnected_or(
                self._pending_pubrecs[packet_id]
            )
        finally:
            del self._pending_pubrecs[packet_id]
        if pubrec_packet.reason_code not in (
            PubRecReasonCode.SUCCESS,
            PubRecReasonCode.NO_MATCHING_SUBSCRIBERS,
        ):
            raise NegativeAckError(pubrec_packet)
        return pubrec_packet

    async def puback(
        self,
        packet_id: int,
        *,
        reason_code: PubAckReasonCode = PubAckReasonCode.SUCCESS,
        reason_str: str | None = None,
        user_properties: list[tuple[str, str]] | None = None,
    ) -> None:
        """Acknowledge receipt of QoS=1 PUBLISH packet.

        Args:
            packet_id: The identifier of the PUBLISH packet to acknowledge.
            reason_code: Indicates the result of an operation. Reason codes of 128 or
                greater indicate failure.
            reason_str: Additional information on the reason as human readable string.
            user_properties: Name/value pairs to send with the packet. The meaning of
                these properties is not defined by the specification. The same name is
                allowed to appear more than once. The order is preserved.
        """
        await self._send(
            PubAckPacket(
                packet_id=packet_id,
                reason_code=reason_code,
                reason_str=reason_str,
                user_properties=user_properties,
            )
        )

    async def pubrec(
        self,
        packet_id: int,
        *,
        reason_code: PubRecReasonCode = PubRecReasonCode.SUCCESS,
        reason_str: str | None = None,
        user_properties: list[tuple[str, str]] | None = None,
    ) -> None:
        """Acknowledge receipt of QoS=2 PUBLISH packet.

        Args:
            packet_id: The identifier of the PUBLISH packet to acknowledge.
            reason_code: Indicates the result of an operation. Reason codes of 128 or
                greater indicate failure.
            reason_str: Additional information on the reason as human readable string.
            user_properties: Name/value pairs to send with the packet. The meaning of
                these properties is not defined by the specification. The same name is
                allowed to appear more than once. The order is preserved.
        """
        await self._send(
            PubRecPacket(
                packet_id=packet_id,
                reason_code=reason_code,
                reason_str=reason_str,
                user_properties=user_properties,
            )
        )

    async def pubrel(
        self,
        packet_id: int,
        *,
        reason_code: PubRelReasonCode = PubRelReasonCode.SUCCESS,
        reason_str: str | None = None,
        user_properties: list[tuple[str, str]] | None = None,
    ) -> PubCompPacket:
        """Acknowledge receipt of PUBREC packet (QoS=2 PUBLISH flow).

        Args:
            packet_id: The identifier of the PUBLISH packet to acknowledge.
            reason_code: Indicates the result of an operation. Reason codes of 128 or
                greater indicate failure.
            reason_str: Additional information on the reason as human readable string.
            user_properties: Name/value pairs to send with the packet. The meaning of
                these properties is not defined by the specification. The same name is
                allowed to appear more than once. The order is preserved.

        Returns:
            The PUBCOMP response from the broker.
        """
        self._pending_pubcomps[packet_id] = asyncio.Future()
        try:
            await self._send(
                PubRelPacket(
                    packet_id=packet_id,
                    reason_code=reason_code,
                    reason_str=reason_str,
                    user_properties=user_properties,
                )
            )
            pubcomp_packet = await self._disconnected_or(
                self._pending_pubcomps[packet_id]
            )
        finally:
            del self._pending_pubcomps[packet_id]
        if pubcomp_packet.reason_code != PubCompReasonCode.SUCCESS:
            raise NegativeAckError(pubcomp_packet)
        return pubcomp_packet

    async def pubcomp(
        self,
        packet_id: int,
        *,
        reason_code: PubCompReasonCode = PubCompReasonCode.SUCCESS,
        reason_str: str | None = None,
        user_properties: list[tuple[str, str]] | None = None,
    ) -> None:
        """Acknowledge receipt of PUBREL packet (QoS=2 PUBLISH flow).

        Args:
            packet_id: The identifier of the PUBLISH packet to acknowledge.
            reason_code: Indicates the result of an operation. Reason codes of 128 or
                greater indicate failure.
            reason_str: Additional information on the reason as human readable string.
            user_properties: Name/value pairs to send with the packet. The meaning of
                these properties is not defined by the specification. The same name is
                allowed to appear more than once. The order is preserved.
        """
        await self._send(
            PubCompPacket(
                packet_id=packet_id,
                reason_code=reason_code,
                reason_str=reason_str,
                user_properties=user_properties,
            )
        )

    async def subscribe(
        self,
        *topic_filters: TopicFilter,
        subscription_id: int | None = None,
        user_properties: list[tuple[str, str]] | None = None,
    ) -> SubAckPacket:
        """Subscribe to one or more topic filters.

        Args:
            topic_filters: One or more ``TopicFilter`` objects. Sent as a single
                SUBSCRIBE packet.
            subscription_id: The identifier of the subscription. The broker includes
                this value in every message to the client that matches the
                subscription.
            user_properties: Name/value pairs to send with the packet. The meaning of
                these properties is not defined by the specification. The same name is
                allowed to appear more than once. The order is preserved.

        Returns:
            The SUBACK response from the broker.
        """
        packet_id = next(self.packet_ids)
        self._pending_subacks[packet_id] = asyncio.Future()
        try:
            await self._send(
                SubscribePacket(
                    packet_id=packet_id,
                    topic_filters=list(topic_filters),
                    subscription_id=subscription_id,
                    user_properties=user_properties,
                )
            )
            suback_packet = await self._disconnected_or(
                self._pending_subacks[packet_id]
            )
        finally:
            del self._pending_subacks[packet_id]
        if len(suback_packet.reason_codes) != len(topic_filters):
            await self._disconnect_and_close(
                reason_code=DisconnectReasonCode.MALFORMED_PACKET
            )
            msg = "Received malformed packet"
            raise ProtocolError(msg)
        if any(
            reason_code
            not in (
                SubAckReasonCode.GRANTED_QOS_AT_MOST_ONCE,
                SubAckReasonCode.GRANTED_QOS_AT_LEAST_ONCE,
                SubAckReasonCode.GRANTED_QOS_EXACTLY_ONCE,
            )
            for reason_code in suback_packet.reason_codes
        ):
            raise NegativeAckError(suback_packet)
        return suback_packet

    async def unsubscribe(
        self,
        *patterns: str,
        user_properties: list[tuple[str, str]] | None = None,
    ) -> UnsubAckPacket:
        """Unsubscribe from one or more patterns.

        Args:
            patterns: One or more patterns. Sent as a single UNSUBSCRIBE packet.
            user_properties: Name/value pairs to send with the packet. The meaning of
                these properties is not defined by the specification. The same name is
                allowed to appear more than once. The order is preserved.

        Returns:
            The UNSUBACK response from the broker.
        """
        packet_id = next(self.packet_ids)
        self._pending_unsubacks[packet_id] = asyncio.Future()
        try:
            await self._send(
                UnsubscribePacket(
                    packet_id=packet_id,
                    patterns=list(patterns),
                    user_properties=user_properties,
                )
            )
            unsuback_packet = await self._disconnected_or(
                self._pending_unsubacks[packet_id]
            )
        finally:
            del self._pending_unsubacks[packet_id]
        if len(unsuback_packet.reason_codes) != len(patterns):
            await self._disconnect_and_close(
                reason_code=DisconnectReasonCode.MALFORMED_PACKET
            )
            msg = "Received malformed packet"
            raise ProtocolError(msg)
        if any(
            reason_code
            not in (
                UnsubAckReasonCode.SUCCESS,
                UnsubAckReasonCode.NO_SUBSCRIPTION_EXISTED,
            )
            for reason_code in unsuback_packet.reason_codes
        ):
            raise NegativeAckError(unsuback_packet)
        return unsuback_packet

    async def _pingreq(self) -> PingRespPacket:
        self._pending_pingresp = asyncio.Future()
        await self._send(PingReqPacket())
        return await self._disconnected_or(self._pending_pingresp)

    async def _disconnect(
        self,
        *,
        reason_code: DisconnectReasonCode = DisconnectReasonCode.NORMAL_DISCONNECTION,
        session_expiry_interval: int | None = None,
        server_reference: str | None = None,
        reason_str: str | None = None,
        user_properties: list[tuple[str, str]] | None = None,
    ) -> None:
        self._logger.info(
            "Disconnecting %s will message",
            "without"
            if reason_code == DisconnectReasonCode.NORMAL_DISCONNECTION
            else "with",
        )
        await self._send(
            DisconnectPacket(
                reason_code=reason_code,
                session_expiry_interval=session_expiry_interval,
                server_reference=server_reference,
                reason_str=reason_str,
                user_properties=user_properties,
            )
        )

    async def _close_writer_and_reset(self) -> None:
        with contextlib.suppress(OSError):
            self._writer.close()
            await self._writer.wait_closed()
        # Avoid dispatching messages to stale consumers
        self._getters.clear()
        # Discard stale data from the old connection
        self._buffer_in.clear()
        self._connected = asyncio.Future()
        self._disconnected.set_result(None)

    async def _close(self) -> None:
        async with self._disconnection_lock:
            if not hasattr(self, "_disconnected") or self._disconnected.done():
                return
            await self._close_writer_and_reset()

    async def _disconnect_and_close(
        self,
        *,
        reason_code: DisconnectReasonCode = DisconnectReasonCode.NORMAL_DISCONNECTION,
        session_expiry_interval: int | None = None,
        server_reference: str | None = None,
        reason_str: str | None = None,
        user_properties: list[tuple[str, str]] | None = None,
    ) -> None:
        async with self._disconnection_lock:
            if not hasattr(self, "_disconnected") or self._disconnected.done():
                return
            try:
                await self._disconnect(
                    reason_code=reason_code,
                    session_expiry_interval=session_expiry_interval,
                    server_reference=server_reference,
                    reason_str=reason_str,
                    user_properties=user_properties,
                )
            except ConnectError:
                self._logger.warning("Failed to send DISCONNECT")
            await self._close_writer_and_reset()

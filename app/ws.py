"""Live WebSocket connections: telegram_id -> set of open sockets.

A user may have several connections (up to MAX_PER_USER; phone + Desktop, several windows), an event
goes to all of them. One connection per user does not work: windows of one account would kick each other out and
reconnect endlessly (every reconnect rereads the deal).
"""
from fastapi import WebSocket

MAX_PER_USER = 10   # leak protection: when exceeded, close the oldest connection


class WsConnectionManager:
    def __init__(self):
        # telegram_id -> sockets in connection order (dict as an ordered set)
        self.active_connections: dict[str, dict[WebSocket, None]] = {}

    async def connect(self, telegram_id: str, websocket: WebSocket):
        # accept() is not called here: it is already called in the /ws endpoint before the auth check
        sockets = self.active_connections.setdefault(telegram_id, {})
        sockets[websocket] = None
        while len(sockets) > MAX_PER_USER:
            oldest = next(iter(sockets))
            sockets.pop(oldest, None)
            try:
                await oldest.close()
            except Exception:
                pass

    def disconnect(self, telegram_id: str, websocket: WebSocket):
        # Remove exactly this socket; the user's other connections are not touched
        sockets = self.active_connections.get(telegram_id)
        if sockets is None:
            return
        sockets.pop(websocket, None)
        if not sockets:
            del self.active_connections[telegram_id]

    async def send_to_user(self, telegram_id: str, message: dict):
        sockets = self.active_connections.get(telegram_id)
        if not sockets:
            return
        for connection in list(sockets):
            try:
                await connection.send_json(message)
            except Exception as e:
                print(f"Failed to send WS message to {telegram_id}: {e}")
                # Remove only the failed socket
                self.disconnect(telegram_id, connection)

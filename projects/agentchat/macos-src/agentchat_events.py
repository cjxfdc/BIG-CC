"""Bounded per-client event queues. Only the stream owner ever writes its socket."""
from collections import deque
import json
import threading


class Events:
    def __init__(self, maximum=64):
        self.changed=threading.Condition()
        self.clients={}
        self.maximum=maximum
        self.closed=False

    def subscribed(self, rid):
        with self.changed:
            return any(room == rid for room, _ in self.clients.values())

    def publish(self,rid,event):
        with self.changed:
            for room,queue in self.clients.values():
                if room!=rid:
                    continue
                if len(queue)>=64:
                    queue.clear()
                    queue.append(dict(type='resync',roomId=rid))
                queue.append(event)
            self.changed.notify_all()

    def close(self,rid=None):
        with self.changed:
            if rid is None:
                self.closed=True
            for key,(room,_) in list(self.clients.items()):
                if rid is None or room==rid:
                    self.clients.pop(key,None)
            self.changed.notify_all()

    def disconnect(self):
        """Close existing desktop streams without stopping the service."""
        with self.changed:
            self.clients.clear()
            self.changed.notify_all()

    def serve(self,h,rid):
        queue=deque([dict(type="ready",roomId=rid)])
        with self.changed:
            if self.closed or len(self.clients)>=self.maximum:
                return h._send(503,{'error':'实时连接已满，请稍后重试'})
            if not h._valid_session():
                return h._send(401,{"error":"桌面凭据已失效"})
            self.clients[h]=(rid,queue)
        try:
            h.close_connection=True
            h.connection.settimeout(20)
            h.send_response(200)
            h.send_header("Content-Type","text/event-stream; charset=utf-8")
            h.send_header("Cache-Control","no-store")
            h.send_header("Connection","close")
            h.end_headers()
            while True:
                with self.changed:
                    self.changed.wait_for(lambda: queue or h not in self.clients,15)
                    if h not in self.clients:
                        return
                    events=list(queue)
                    queue.clear()
                payload=''.join('data: '+json.dumps(e,ensure_ascii=False)+'\n\n' for e in events)
                h.wfile.write((payload or ': ping\n\n').encode())
                h.wfile.flush()
        except (TimeoutError,ConnectionError,OSError):
            return
        finally:
            with self.changed:
                self.clients.pop(h,None)
